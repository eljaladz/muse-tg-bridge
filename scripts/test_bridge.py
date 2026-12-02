#!/usr/bin/env python3
"""Unit and integration tests for the muse-tg-bridge poller. Stdlib only.

The queue lease tests run the real tgcloud/endpoints/queue.js under Node with
an in-memory SQLite database behind a stub sdk, so the SQL that ships is the
SQL under test. The remaining tests exercise the Python helpers directly.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import tg_api  # noqa: E402
import telegram  # noqa: E402
import transcript  # noqa: E402

_spec = importlib.util.spec_from_file_location("queue_tool", SCRIPTS / "queue.py")
queue_tool = importlib.util.module_from_spec(_spec)
sys.modules["queue_tool"] = queue_tool
_spec.loader.exec_module(queue_tool)


def _message_row(update_id, chat_id, date, text=None, photo=False, document=False,
                 caption=None, media_group_id=None, placeholder=None):
    msg = {"chat": {"id": chat_id}, "date": date}
    if text is not None:
        msg["text"] = text
    if photo:
        msg["photo"] = [{"file_id": "p"}]
    if document:
        msg["document"] = {"file_id": "d"}
    if caption is not None:
        msg["caption"] = caption
    if media_group_id is not None:
        msg["media_group_id"] = media_group_id
    body = {"update_id": update_id, "message": msg}
    return {"update_id": update_id, "body": body,
            "placeholder_message_id": placeholder}


ENDPOINT_HARNESS = r'''
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';

const db = new DatabaseSync(':memory:');
db.exec("CREATE TABLE updates (update_id INTEGER PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL DEFAULT 0, placeholder_message_id INTEGER, claimed_at INTEGER NOT NULL DEFAULT 0)");
db.exec("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL DEFAULT 0)");

function bind(sql, params) {
  const args = [];
  const out = sql.replace(/:([A-Za-z_][A-Za-z0-9_]*)/g, (m, name) => {
    const key = ':' + name;
    if (!params || !(key in params)) return m;
    args.push(params[key]);
    return '?';
  });
  return { sql: out, args };
}
const adapter = {
  async run(sql, params) {
    const { sql: s, args } = bind(sql, params);
    const stmt = db.prepare(s);
    if (/returning/i.test(s)) {
      const rows = stmt.all(...args);
      return { rowsAffected: rows.length, rows };
    }
    const info = stmt.run(...args);
    return { rowsAffected: Number(info.changes), rows: [] };
  },
  async all(sql, params) {
    const { sql: s, args } = bind(sql, params);
    return db.prepare(s).all(...args);
  },
  async get(sql, params) {
    const { sql: s, args } = bind(sql, params);
    return db.prepare(s).get(...args) ?? null;
  },
};
globalThis.__dbAdapter = adapter;

const { insertUpdate } = await import(pathToFileURL(process.argv[3]).href);
await insertUpdate({ update_id: 1 }, 555);
await insertUpdate({ update_id: 2 }, null);
const { default: endpoint } = await import(pathToFileURL(process.argv[2]).href);
const out = {};
out.first = await endpoint({ op: 'read' }, {});
out.second = await endpoint({ op: 'read' }, {});
db.prepare('UPDATE updates SET claimed_at = 0 WHERE update_id = 1').run();
out.reclaimed = await endpoint({ op: 'read' }, {});
out.count_processing = await endpoint({ op: 'count' }, {});
out.release = await endpoint({ op: 'release', ids: [1] }, {});
out.ack = await endpoint({ op: 'ack', ids: [1, 2] }, {});
out.count_after = await endpoint({ op: 'count' }, {});
db.prepare("INSERT INTO config (key, value) VALUES ('owner_chat_id', '42'), ('bot_username', 'bridge_bot')").run();
out.settings = await endpoint({ op: 'settings' }, {});
console.log(JSON.stringify(out));
'''


def _run_endpoint_harness():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the queue lease test")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        stub_db = d / "stub-db.mjs"
        stub_sdk = d / "stub-sdk.mjs"
        loader = d / "loader.mjs"
        harness = d / "harness.mjs"
        stub_db.write_text("export default globalThis.__dbAdapter;\n")
        stub_sdk.write_text("export class EndpointError extends Error {}\n")
        loader.write_text(
            "import { pathToFileURL } from 'node:url';\n"
            "const stubs = {"
            f" 'sdk': pathToFileURL({json.dumps(str(stub_sdk))}).href,"
            f" 'sdk/db': pathToFileURL({json.dumps(str(stub_db))}).href"
            " };\n"
            "export async function resolve(specifier, context, next) {\n"
            "  if (specifier in stubs) return { url: stubs[specifier], shortCircuit: true };\n"
            "  return next(specifier, context);\n"
            "}\n"
        )
        harness.write_text(ENDPOINT_HARNESS)
        endpoint = ROOT / "tgcloud" / "endpoints" / "queue.js"
        queue_lib = ROOT / "tgcloud" / "lib" / "queue.js"
        proc = subprocess.run(
            [node, "--experimental-loader", str(loader), str(harness),
             str(endpoint), str(queue_lib)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"queue endpoint harness failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class StateCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state = self.tmp / "poll-state.json"
        self.patches = [
            mock.patch.object(tg_api, "POLL_STATE_PATH", self.state),
            mock.patch.object(transcript, "TRANSCRIPT_DIR", self.tmp / "transcripts"),
            mock.patch.object(telegram, "OUTGOING", self.tmp / "outgoing"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)


class QueueLeaseTests(StateCase):
    @classmethod
    def setUpClass(cls):
        cls.results = _run_endpoint_harness()

    def test_read_claims_rows(self):
        rows = self.results["first"]["rows"]
        self.assertEqual([r["update_id"] for r in rows], [1, 2])
        self.assertEqual(rows[0]["placeholder_message_id"], 555)
        self.assertEqual(self.results["first"]["count"], 2)

    def test_concurrent_read_hands_out_nothing(self):
        self.assertEqual(self.results["second"]["rows"], [])
        self.assertEqual(self.results["second"]["count"], 0)

    def test_stale_claim_is_reclaimed(self):
        self.assertEqual([r["update_id"] for r in self.results["reclaimed"]["rows"]], [1])

    def test_count_includes_processing(self):
        self.assertEqual(self.results["count_processing"]["rows"], 2)

    def test_release_returns_row_to_pending(self):
        self.assertEqual(self.results["release"]["released"], 1)

    def test_ack_removes_rows(self):
        self.assertEqual(self.results["ack"]["acked"], 2)
        self.assertEqual(self.results["count_after"]["rows"], 0)

    def test_settings_are_deterministic(self):
        s = self.results["settings"]
        self.assertEqual(s["owner_chat_id"], 42)
        self.assertEqual(s["bot_username"], "bridge_bot")
        self.assertEqual(s["allowed_group_ids"], [])


class OwnerTests(StateCase):
    def test_environment_owner_wins(self):
        with mock.patch.dict(os.environ, {"OWNER_CHAT_ID": "42"}, clear=True):
            self.assertEqual(queue_tool._owner_chat_id("app1", {}), 42)

    def test_settings_owner_is_used_without_environment(self):
        state = {"mode": "serverless"}
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(queue_tool, "_serverless_settings",
                                   return_value={"owner_chat_id": 7}):
            self.assertEqual(queue_tool._owner_chat_id("app1", state), 7)
        self.assertEqual(state["owner_chat_id"], 7)

    def test_unknown_owner_rejects_everything(self):
        rows = [_message_row(1, 5, 100, text="hi")]
        kept, skipped = queue_tool._apply_chat_filter(rows, None)
        self.assertEqual(kept, [])
        self.assertEqual(len(skipped), 1)

    def test_allowed_group_is_kept(self):
        rows = [_message_row(1, 5, 100, text="hi"),
                _message_row(2, 6, 101, text="hi")]
        kept, skipped = queue_tool._apply_chat_filter(rows, 6, allowed_group_ids=[5])
        self.assertEqual([r["update_id"] for r in kept], [1, 2])
        self.assertEqual(skipped, [])

    def test_unlisted_group_is_skipped(self):
        rows = [_message_row(1, 5, 100, text="hi"),
                _message_row(2, 6, 101, text="hi")]
        kept, skipped = queue_tool._apply_chat_filter(rows, 6, allowed_group_ids=[99])
        self.assertEqual([r["update_id"] for r in kept], [2])
        self.assertEqual([r["update_id"] for r in skipped], [1])

    def test_state_save_preserves_flood_until(self):
        tg_api.update_poll_state({"flood_until": 123.0})
        state = queue_tool._load_state()
        state["mode"] = "getupdates"
        queue_tool._save_state(state)
        saved = tg_api.load_poll_state()
        self.assertEqual(saved["flood_until"], 123.0)
        self.assertEqual(saved["mode"], "getupdates")


class ReadPipelineTests(StateCase):
    def _read(self, bodies, owner, groups=(), state=None):
        rows = [{"update_id": b["update_id"], "body": json.dumps(b),
                 "placeholder_message_id": None} for b in bodies]
        rows[-1]["placeholder_message_id"] = 555
        acked = []
        with mock.patch.object(queue_tool, "_run", return_value={"rows": rows}), \
                mock.patch.object(queue_tool, "_owner_chat_id", return_value=owner), \
                mock.patch.object(queue_tool, "_allowed_group_ids",
                                  return_value=None if groups is None else list(groups)), \
                mock.patch.object(queue_tool, "_ack",
                                  side_effect=lambda state, app, ids, **kw: acked.extend(ids)):
            out = queue_tool._serverless_read(
                state or {"mode": "serverless"}, "app1")
        return out, acked

    def test_rejected_rows_are_deleted_not_reclaimed(self):
        bodies = [
            {"update_id": 1, "message": {"chat": {"id": 9}, "date": 1, "text": "group"}},
            {"update_id": 2, "message": {"chat": {"id": 7}, "date": 2, "text": "owner"}},
        ]
        out, acked = self._read(bodies, owner=7)
        self.assertEqual(acked, [1])
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["rows"][0]["update_ids"], [2])

    def test_unresolved_owner_does_not_wipe_queue(self):
        bodies = [{"update_id": 1, "message": {"chat": {"id": 9}, "date": 1, "text": "x"}}]
        out, acked = self._read(bodies, owner=None)
        self.assertEqual(acked, [])
        self.assertEqual(out["skipped"], 1)

    def test_placeholder_reaches_the_task(self):
        bodies = [{"update_id": 2, "message": {"chat": {"id": 7}, "date": 2, "text": "owner"}}]
        out, _ = self._read(bodies, owner=7)
        self.assertEqual(out["rows"][0]["placeholder_message_id"], 555)

    def test_unknown_group_scope_keeps_rows_unacked(self):
        bodies = [{"update_id": 1, "message": {"chat": {"id": -1001}, "date": 1, "text": "hi"}}]
        out, acked = self._read(bodies, owner=7, groups=None)
        self.assertEqual(acked, [])
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["rows"], [])

    def test_successful_read_resets_failures(self):
        bodies = [{"update_id": 2, "message": {"chat": {"id": 7}, "date": 2, "text": "hi"}}]
        state = {"mode": "serverless", "failures": 2}
        self._read(bodies, owner=7, state=state)
        self.assertEqual(state["failures"], 0)


class CoalesceTests(StateCase):
    def test_text_then_uncaptioned_photo_coalesces(self):
        rows = [_message_row(1, 7, 100, text="look"),
                _message_row(2, 7, 110, photo=True)]
        tasks = queue_tool._coalesce(rows)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["update_ids"], [1, 2])

    def test_window_expiry_splits(self):
        rows = [_message_row(1, 7, 100, text="look"),
                _message_row(2, 7, 131, photo=True)]
        self.assertEqual(len(queue_tool._coalesce(rows)), 2)

    def test_captioned_photo_splits(self):
        rows = [_message_row(1, 7, 100, text="look"),
                _message_row(2, 7, 101, photo=True, caption="a cat")]
        self.assertEqual(len(queue_tool._coalesce(rows)), 2)

    def test_media_group_coalesces(self):
        rows = [_message_row(1, 7, 100, photo=True, media_group_id="g1"),
                _message_row(2, 7, 101, photo=True, media_group_id="g1"),
                _message_row(3, 7, 102, photo=True, media_group_id="g1")]
        tasks = queue_tool._coalesce(rows)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["update_ids"], [1, 2, 3])

    def test_chat_change_splits(self):
        rows = [_message_row(1, 7, 100, text="a"),
                _message_row(2, 8, 101, text="b")]
        self.assertEqual(len(queue_tool._coalesce(rows)), 2)

    def test_placeholder_propagates_from_later_row(self):
        rows = [_message_row(1, 7, 100, text="look"),
                _message_row(2, 7, 101, photo=True, placeholder=77)]
        tasks = queue_tool._coalesce(rows)
        self.assertEqual(tasks[0]["placeholder_message_id"], 77)

    def test_sibling_arrival_bubbles_are_deleted(self):
        rows = [_message_row(1, 7, 100, photo=True, media_group_id="g1", placeholder=111),
                _message_row(2, 7, 101, photo=True, media_group_id="g1", placeholder=222)]
        with mock.patch.object(telegram, "delete_message") as drop:
            tasks = queue_tool._coalesce(rows)
        self.assertEqual(tasks[0]["placeholder_message_id"], 111)
        drop.assert_called_once_with(7, 222)

    def test_discard_failure_is_logged(self):
        err = io.StringIO()
        with mock.patch.object(telegram, "delete_message",
                               side_effect=RuntimeError("nope")), \
                contextlib.redirect_stderr(err):
            queue_tool._discard_bubble(7, 222)
        self.assertIn("bubble delete failed", err.getvalue())


class DownloadTests(StateCase):
    def _download(self, file_path="documents/file_123.zip"):
        with mock.patch.object(telegram, "get_file",
                               return_value={"file_path": file_path}), \
                mock.patch.object(telegram, "INCOMING", self.tmp / "incoming"), \
                mock.patch.object(telegram, "_token", return_value="123:ABC"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            open_.return_value.__enter__.return_value.read.return_value = b"bytes"
            result = telegram.download("file-id", 42)
        return open_.call_args.args[0].full_url, result

    def test_download_url_uses_file_bot_prefix(self):
        url, _ = self._download()
        self.assertEqual(
            url,
            "https://api.telegram.org/file/bot123:ABC/documents/file_123.zip")

    def test_download_saves_under_update_id(self):
        _, result = self._download()
        self.assertTrue(result["local_path"].endswith("42_file_123.zip"))
        self.assertEqual(result["file_path"], "documents/file_123.zip")
        self.assertEqual(result["size"], 5)


class CommandTests(StateCase):
    def test_commands_are_exact(self):
        self.assertEqual(queue_tool._command_of("/new"), "new")
        self.assertEqual(queue_tool._command_of("/reset@bridge_bot"), "reset")
        self.assertEqual(queue_tool._command_of("/status"), "status")
        self.assertEqual(queue_tool._command_of("/help"), "help")
        self.assertIsNone(queue_tool._command_of("/new now"))
        self.assertIsNone(queue_tool._command_of("hello"))

    def test_new_clears_transcript_and_acks(self):
        transcript.append_turn(7, "user", "old context")
        row = _message_row(5, 7, 100, text="/new")
        sent, acked = [], []
        with mock.patch.object(queue_tool, "_ack",
                                  side_effect=lambda state, app, ids, **kw: acked.extend(ids)), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, text, **kw: sent.append((chat, text))):
            remaining, handled = queue_tool._handle_commands(
                {"mode": "serverless", "owner_chat_id": 7}, "app1", [row], {7})
        self.assertEqual(remaining, [])
        self.assertEqual(handled, 1)
        self.assertEqual(acked, [5])
        self.assertEqual(sent, [(7, "Session reset. Context cleared.")])
        self.assertEqual(transcript.get_history(7), [])

    def test_command_edits_the_arrival_bubble(self):
        row = _message_row(9, 7, 100, text="/help", placeholder=555)
        edited, sent = [], []
        with mock.patch.object(queue_tool, "_ack"), \
                mock.patch.object(telegram, "edit_message_text",
                                  side_effect=lambda chat, mid, text: edited.append((chat, mid, text))), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, text, **kw: sent.append((chat, text))):
            queue_tool._handle_commands(
                {"mode": "serverless", "owner_chat_id": 7}, "app1", [row], {7})
        self.assertEqual(edited, [(7, 555, queue_tool.HELP_TEXT)])
        self.assertEqual(sent, [])

    def test_command_falls_back_to_send_when_edit_fails(self):
        row = _message_row(9, 7, 100, text="/help", placeholder=555)
        sent = []
        with mock.patch.object(queue_tool, "_ack"), \
                mock.patch.object(telegram, "edit_message_text",
                                  side_effect=RuntimeError("gone")), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, text, **kw: sent.append((chat, text))):
            queue_tool._handle_commands(
                {"mode": "serverless", "owner_chat_id": 7}, "app1", [row], {7})
        self.assertEqual(sent, [(7, queue_tool.HELP_TEXT)])

    def test_group_command_needs_allowlisted_chat(self):
        row = _message_row(9, 55, 100, text="/help")
        with mock.patch.object(queue_tool, "_ack") as ack, \
                mock.patch.object(telegram, "send_message") as send:
            remaining, handled = queue_tool._handle_commands(
                {"mode": "serverless"}, "app1", [row], {7})
        self.assertEqual(remaining, [row])
        self.assertEqual(handled, 0)
        ack.assert_not_called()
        send.assert_not_called()

    def test_placeholder_can_be_edited_with_a_plain_step_log(self):
        log = ("🐍 python3 scripts/queue.py read\n"
               "📖 Read tgcloud/handlers/message.js\n"
               "🔍 Searching Telegram Bot API file URL\n"
               "✉️ Delivering response")
        with mock.patch.object(
                telegram, "api",
                return_value={"ok": True, "result": {"message_id": 555}}) as api:
            telegram.edit_message_text(7, 555, log)
        self.assertEqual(api.call_args.args[0], "editMessageText")
        payload = api.call_args.args[1]
        self.assertEqual(payload["message_id"], 555)
        # plain unformatted text: the log goes out verbatim, one emoji
        # action line each, with no parse mode and no markup wrapper
        self.assertEqual(payload["text"], log)
        self.assertNotIn("parse_mode", payload)


class ChunkTests(StateCase):
    def test_short_text_uses_send_message(self):
        with mock.patch.object(telegram, "send_message",
                               return_value={"message_id": 1}) as send:
            out = telegram.send_smart(7, "hello")
        self.assertEqual(out["method"], "message")
        self.assertEqual(send.call_count, 1)

    def test_long_text_splits_on_paragraphs(self):
        text = "\n\n".join(("p%d " % i) + "x" * 1200 for i in range(7))
        chunks = telegram.chunk_text(text)
        self.assertGreater(len(chunks), 1)
        for i, chunk in enumerate(chunks, 1):
            self.assertLessEqual(len(chunk), telegram.MAX_TEXT)
            self.assertIn(f"({i}/{len(chunks)})", chunk)

    def test_short_text_fits_one_chunk(self):
        self.assertEqual(telegram.chunk_text("hello"), ["hello"])

    def test_html_tags_are_balanced_per_chunk(self):
        text = "<b>" + ("a" * 100 + " ") * 90 + "</b>"
        chunks = telegram.chunk_text(text)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))

    def test_oversized_text_falls_back_to_document(self):
        text = "x" * 40000
        with mock.patch.object(telegram, "send_file",
                               return_value={"message_id": 2}) as send:
            out = telegram.send_smart(7, text)
        self.assertEqual(out["method"], "document")
        self.assertTrue(Path(out["path"]).is_file())
        caption = send.call_args.args[3]
        self.assertLessEqual(len(caption), telegram.MAX_CAPTION)

    def test_more_than_eight_chunks_falls_back_to_document(self):
        text = "\n\n".join("y" * 3200 for _ in range(9))
        with mock.patch.object(telegram, "send_file",
                               return_value={"message_id": 3}) as send:
            out = telegram.send_smart(7, text)
        self.assertEqual(out["method"], "document")
        self.assertTrue(Path(out["path"]).is_file())
        self.assertEqual(send.call_count, 1)

    def test_send_file_truncates_caption(self):
        path = self.tmp / "f.txt"
        path.write_text("x")
        with mock.patch.object(telegram, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            open_.return_value.__enter__.return_value.read.return_value = b'{"ok":true,"result":{}}'
            telegram.send_file(7, "document", str(path), caption="c" * 5000)
        body = open_.call_args.args[0].data
        self.assertIn(b"c" * 1024, body)
        self.assertNotIn(b"c" * 1025, body)


class FloodTests(StateCase):
    def test_retry_after_parsing(self):
        self.assertEqual(telegram._retry_after('{"parameters":{"retry_after":12}}'), 12.0)
        self.assertEqual(telegram._retry_after("not json"), 30.0)
        self.assertEqual(telegram._retry_after("{}"), 30.0)

    def test_cooldown_persists_and_is_read_back(self):
        tg_api.record_flood(30)
        saved = json.loads(self.state.read_text())
        self.assertGreater(saved["flood_until"], time.time() + 25)
        self.assertTrue(tg_api.check_flood_cooldown()["cooling"])
        self.assertGreater(telegram._flood_remaining(), 0)

    def test_outbound_call_refused_during_cooldown(self):
        tg_api.record_flood(30)
        with mock.patch.object(telegram, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            with self.assertRaises(RuntimeError):
                telegram.api("sendMessage", {"chat_id": 7, "text": "x"})
        open_.assert_not_called()

    def test_http_429_records_retry_after(self):
        err = urllib.error.HTTPError(
            "https://x", 429, "Too Many Requests", {},
            io.BytesIO(b'{"parameters":{"retry_after":7}}'))
        with mock.patch.object(telegram, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError):
                telegram.api("sendMessage", {"chat_id": 7, "text": "x"})
        saved = json.loads(self.state.read_text())
        self.assertAlmostEqual(saved["flood_until"], time.time() + 7, delta=3)

    def test_document_upload_is_gated_too(self):
        tg_api.record_flood(30)
        path = self.tmp / "f.txt"
        path.write_text("x")
        with mock.patch.object(telegram, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            with self.assertRaises(RuntimeError):
                telegram.send_file(7, "document", str(path))
        open_.assert_not_called()


class TypingTests(StateCase):
    def test_typing_loop_stops_at_ttl(self):
        pulses = []
        with mock.patch.object(telegram, "send_chat_action",
                               side_effect=lambda chat, **kw: pulses.append(chat)), \
                contextlib.redirect_stdout(io.StringIO()):
            started = time.monotonic()
            result = telegram.typing_loop(7, interval=0.01, max_duration=0.08,
                                          thread_id=99)
            elapsed = time.monotonic() - started
        self.assertTrue(result["ok"])
        self.assertLess(elapsed, 2.0)
        self.assertGreaterEqual(len(pulses), 1)


class TranscriptTests(StateCase):
    def test_append_and_bounded_history(self):
        for i in range(20):
            transcript.append_turn(7, "user", f"m{i}")
        history = transcript.get_history(7, max_turns=15)
        self.assertEqual(len(history), 15)
        self.assertEqual(history[0]["text"], "m5")
        self.assertEqual(history[-1]["text"], "m19")

    def test_media_files_round_trip(self):
        transcript.append_turn(7, "user", "photo", media_files=["a.jpg"])
        self.assertEqual(transcript.get_history(7)[0]["media_files"], ["a.jpg"])

    def test_clear_removes_history(self):
        transcript.append_turn(7, "user", "hi")
        self.assertTrue(transcript.clear_history(7))
        self.assertEqual(transcript.get_history(7), [])

    def test_corrupt_lines_are_skipped(self):
        transcript.append_turn(7, "user", "good")
        path = transcript.TRANSCRIPT_DIR / "7.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write("not json\n")
        self.assertEqual(len(transcript.get_history(7)), 1)


if __name__ == "__main__":
    unittest.main()