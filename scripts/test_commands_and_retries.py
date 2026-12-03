#!/usr/bin/env python3
"""Bounded retries, unknown-command replies, queue health, and menu sync.

Stdlib only. The queue ops run the real `tgcloud/endpoints/queue.js` under
Node with `node:sqlite` behind a stub `sdk`, so the SQL under test is the
SQL that ships. The poller and CLI layers are exercised with mocks.
"""
import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import queue_scope  # noqa: E402
import queue_tasks  # noqa: E402
import tg_client  # noqa: E402
import tg_media  # noqa: E402
import tg_outbound  # noqa: E402

import telegram  # noqa: E402
import queue_msgs  # noqa: E402
from queue_msgs import COMMANDS, COMMAND_NAMES, command_menu, unknown_command  # noqa: E402

def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


queue_tool = _load("queue_tool", "queue.py")
commands_cli = _load("commands_cli", "commands.py")

QUEUE_ENDPOINT = ROOT / "tgcloud" / "endpoints" / "queue.js"

# Mirrors tgcloud/schema.js `updates`; add every new column here too.
ENDPOINT_HARNESS = r'''
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';

const db = new DatabaseSync(':memory:');
db.exec("CREATE TABLE updates (update_id INTEGER PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL DEFAULT 0, placeholder_message_id INTEGER, claimed_at INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)");
const ins = db.prepare('INSERT INTO updates (update_id, body, status, created_at, claimed_at, attempts) VALUES (?, ?, ?, ?, ?, ?)');
const now = Math.floor(Date.now() / 1000);
ins.run(1, '{"update_id":1}', 'processing', 1000, now, 0);
ins.run(2, '{"update_id":2}', 'processing', 500, now, 2);
ins.run(3, '{"update_id":3}', 'abandoned', 400, 0, 3);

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

const { default: endpoint } = await import(pathToFileURL(process.argv[2]).href);
const row = (id) => db.prepare('SELECT status, attempts, claimed_at FROM updates WHERE update_id = ?').get(id);
const out = {};
out.count_before = await endpoint({ op: 'count' }, {});
out.release = await endpoint({ op: 'release', ids: [1, 2] }, {});
out.row1 = row(1);
out.row2 = row(2);
out.row3 = row(3);
out.read = await endpoint({ op: 'read' }, {});
out.count_after = await endpoint({ op: 'count' }, {});
console.log(JSON.stringify(out));
'''


def _run_endpoint_harness():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the queue op tests")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "stub-db.mjs").write_text("export default globalThis.__dbAdapter;\n")
        (d / "stub-sdk.mjs").write_text("export class EndpointError extends Error {}\n")
        loader = d / "loader.mjs"
        loader.write_text(
            "import { pathToFileURL } from 'node:url';\n"
            "export async function resolve(specifier, context, next) {\n"
            "  const map = {"
            f" 'sdk': {json.dumps(str(d / 'stub-sdk.mjs'))},"
            f" 'sdk/db': {json.dumps(str(d / 'stub-db.mjs'))} }};\n"
            "  if (specifier in map) {\n"
            "    return { url: pathToFileURL(map[specifier]).href, shortCircuit: true };\n"
            "  }\n"
            "  return next(specifier, context);\n"
            "}\n"
        )
        (d / "harness.mjs").write_text(ENDPOINT_HARNESS)
        proc = subprocess.run(
            [node, "--experimental-loader", str(loader), str(d / "harness.mjs"),
             str(QUEUE_ENDPOINT)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"queue harness failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class QueueRetryTests(unittest.TestCase):
    """`release` is bounded; `read` never hands an abandoned row out."""

    @classmethod
    def setUpClass(cls):
        cls.out = _run_endpoint_harness()

    def test_release_below_threshold_returns_to_pending(self):
        self.assertEqual(self.out["row1"]["status"], "pending")
        self.assertEqual(self.out["row1"]["attempts"], 1)

    def test_release_at_threshold_abandons_and_clears_claim(self):
        self.assertEqual(self.out["row2"]["status"], "abandoned")
        self.assertEqual(self.out["row2"]["attempts"], 3)
        self.assertEqual(self.out["row2"]["claimed_at"], 0)

    def test_release_reports_both_counts(self):
        self.assertEqual(self.out["release"]["released"], 2)
        self.assertEqual(self.out["release"]["abandoned"], 1)

    def test_count_reports_rows_abandoned_and_oldest(self):
        before = self.out["count_before"]
        self.assertEqual(before["rows"], 2)          # rows 1 and 2
        self.assertEqual(before["abandoned"], 1)     # row 3
        self.assertEqual(before["oldest_created_at"], 500)

    def test_read_never_returns_abandoned_rows(self):
        ids = [r["update_id"] for r in self.out["read"]["rows"]]
        self.assertEqual(ids, [1])
        self.assertNotIn(3, ids)

    def test_claim_sql_excludes_abandoned(self):
        source = QUEUE_ENDPOINT.read_text()
        claim = source.split("const CLAIM_SQL")[1].split(";")[0]
        self.assertIn("!= 'abandoned'", claim)

    def test_count_tracks_the_read_claim(self):
        after = self.out["count_after"]
        self.assertEqual(after["rows"], 1)
        self.assertEqual(after["abandoned"], 2)


class UnknownCommandTests(unittest.TestCase):
    def test_unknown_tokens_are_returned(self):
        for text in ("/statsu", "/repo-status", "/updat"):
            self.assertEqual(unknown_command(text), text)

    def test_registered_and_multitoken_are_not_unknown(self):
        for text in ("/status", "/status@bridge_bot", "/ask", "/image",
                     "/ask@bridge_bot do X", "hello", "/new"):
            self.assertIsNone(unknown_command(text), text)

    def test_the_registry_is_six_commands(self):
        self.assertEqual(list(COMMAND_NAMES),
                         ["new", "reset", "status", "help", "ask", "image"])
        self.assertNotIn("update", COMMAND_NAMES)

    def test_help_text_lists_exactly_the_registry(self):
        listed = [line.split(" - ")[0].lstrip("/")
                  for line in queue_tool.HELP_TEXT.splitlines()
                  if line.startswith("/")]
        self.assertEqual(listed, list(COMMAND_NAMES))

    def test_unknown_text_lists_exactly_the_registry(self):
        rendered = queue_tool.UNKNOWN_COMMAND_TEXT.format(token="/x")
        listed = [t.lstrip("/") for t in rendered.split("Available: ")[1].split(", ")]
        self.assertEqual(listed, list(COMMAND_NAMES))

    def test_registry_descriptions_fit_telegram(self):
        for _, desc in COMMANDS:
            self.assertLessEqual(len(desc), 60, desc)


class UnknownCommandReplyTests(unittest.TestCase):
    """The core assertion: a typo costs no model turn."""

    def _row(self, text, placeholder=None):
        return {"update_id": 5,
                "body": {"update_id": 5, "message": {
                    "message_id": 5, "date": 1, "text": text,
                    "chat": {"id": 7}, "from": {"id": 7}}},
                "placeholder_message_id": placeholder}

    def _handle(self, row):
        sent, acked = [], []
        with mock.patch.object(queue_tool, "_ack",
                               side_effect=lambda state, app, ids, **kw: acked.extend(ids)), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, text, **kw: sent.append((chat, text))), \
                mock.patch.object(telegram, "edit_message_text",
                                  side_effect=lambda chat, mid, text: sent.append((chat, text))):
            remaining, handled = queue_tool._handle_commands(
                {"mode": "serverless"}, "app1", [row], {7})
        return remaining, handled, sent, acked

    def test_unknown_command_is_answered_and_acked(self):
        remaining, handled, sent, acked = self._handle(self._row("/statsu"))
        self.assertEqual(remaining, [])
        self.assertEqual(handled, 1)
        self.assertEqual(acked, [5])
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            sent[0][1],
            "Unknown command: /statsu. Available: /new, /reset, /status, "
            "/help, /ask, /image")

    def test_unknown_command_yields_zero_tasks(self):
        row = self._row("/repo-status")
        remaining, handled, _, _ = self._handle(row)
        self.assertEqual(queue_tool._coalesce(remaining), [])
        self.assertEqual(handled, 1)

    def test_reply_edits_the_arrival_bubble_when_present(self):
        remaining, _, sent, _ = self._handle(self._row("/statsu", placeholder=99))
        self.assertEqual(remaining, [])
        self.assertTrue(sent[0][1].startswith("Unknown command: /statsu."))

    def test_multi_token_unregistered_text_is_a_prompt(self):
        remaining, handled, sent, acked = self._handle(self._row("/foo bar"))
        self.assertEqual([r["update_id"] for r in remaining], [5])
        self.assertEqual(handled, 0)
        self.assertEqual(sent, [])
        self.assertEqual(acked, [])

    def test_registered_command_with_remainder_is_still_a_prompt(self):
        # `/status extra` behaved as ordinary text before the routing
        # commands existed and must keep doing so.
        remaining, handled, sent, acked = self._handle(self._row("/status extra"))
        self.assertEqual([r["update_id"] for r in remaining], [5])
        self.assertEqual(handled, 0)
        self.assertEqual(sent, [])
        self.assertEqual(acked, [])


class RoutingCommandTests(unittest.TestCase):
    """`/ask` and `/image` route a remainder to the agent, in code."""

    def _row(self, text):
        return {"update_id": 5,
                "body": {"update_id": 5, "message": {
                    "message_id": 5, "date": 1, "text": text,
                    "chat": {"id": 7}, "from": {"id": 7}}},
                "placeholder_message_id": None}

    def _handle(self, text):
        row = self._row(text)
        sent, acked = [], []
        with mock.patch.object(queue_tool, "_ack",
                               side_effect=lambda s, a, ids, **kw: acked.extend(ids)), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, t, **kw: sent.append(t)), \
                mock.patch.object(telegram, "edit_message_text",
                                  side_effect=lambda chat, mid, t: sent.append(t)):
            remaining, handled = queue_tool._handle_commands(
                {"mode": "serverless"}, "app1", [row], {7})
        return remaining, handled, sent, acked

    def _tasks(self, remaining):
        return queue_tool._coalesce(remaining, None, None)

    def test_ask_routes_the_remainder_to_one_task(self):
        remaining, handled, sent, acked = self._handle("/ask hello world")
        tasks = self._tasks(remaining)
        self.assertEqual(handled, 0)
        self.assertEqual(sent, [])
        self.assertEqual(acked, [])
        self.assertEqual(len(tasks), 1)
        self.assertEqual(
            tasks[0]["bodies"][0]["message"]["text"], "hello world")
        self.assertIsNone(tasks[0]["intent"])

    def test_ask_without_a_remainder_is_answered_in_code(self):
        remaining, handled, sent, acked = self._handle("/ask")
        self.assertEqual(remaining, [])
        self.assertEqual(handled, 1)
        self.assertEqual(acked, [5])
        self.assertEqual(sent, ["Usage: /ask <text>"])

    def test_image_routes_with_the_intent_flag(self):
        remaining, handled, sent, acked = self._handle("/image a neon cube")
        tasks = self._tasks(remaining)
        self.assertEqual(handled, 0)
        self.assertEqual(sent, [])
        self.assertEqual(acked, [])
        self.assertEqual(len(tasks), 1)
        self.assertEqual(
            tasks[0]["bodies"][0]["message"]["text"], "a neon cube")
        self.assertEqual(tasks[0]["intent"], "image")

    def test_image_without_a_remainder_is_answered_in_code(self):
        remaining, handled, sent, acked = self._handle("/image")
        self.assertEqual(remaining, [])
        self.assertEqual(handled, 1)
        self.assertEqual(acked, [5])
        self.assertEqual(sent, ["Usage: /image <prompt>"])

    def test_mention_suffix_is_stripped_before_routing(self):
        remaining, handled, _, _ = self._handle("/ask@bridge_bot do X")
        tasks = self._tasks(remaining)
        self.assertEqual(handled, 0)
        self.assertEqual(
            tasks[0]["bodies"][0]["message"]["text"], "do X")

    def test_routed_task_does_not_merge_with_a_neighbour(self):
        remaining, _, _, _ = self._handle("/ask one")
        remaining.append(self._row("plain follow-up"))
        tasks = self._tasks(remaining)
        self.assertEqual(len(tasks), 2)


class ImportSurfaceTests(unittest.TestCase):
    """A future move must not silently break importers of the facade."""

    PUBLIC = ("send_message", "send_smart", "send_file", "send_rich_message",
              "send_chat_action", "typing_loop", "edit_message_text",
              "delete_message", "download", "get_file", "get_updates", "api",
              "set_my_commands", "get_my_commands", "delete_my_commands",
              "chunk_text", "has_rich_markup", "INCOMING", "OUTGOING",
              "MAX_TEXT", "MAX_DOCUMENT", "MAX_CHUNKS", "MAX_CAPTION",
              "_bot_url", "_token", "_flood_remaining", "_check",
              "_note_flood", "_retry_after", "_surrogate")

    def test_telegram_facade_still_exports_every_public_name(self):
        missing = [n for n in self.PUBLIC if not hasattr(telegram, n)]
        self.assertEqual(missing, [])

    def test_the_split_modules_are_importable(self):
        for mod in (tg_client, tg_media, tg_outbound, queue_scope, queue_tasks,
                    queue_msgs):
            self.assertTrue(mod.__name__)

    def test_poller_public_entry_points_resolve(self):
        for name in ("cmd_read", "cmd_ack", "cmd_release", "cmd_count",
                     "_handle_commands", "_serverless_read"):
            self.assertTrue(callable(getattr(queue_tool, name)), name)


class StatusTests(unittest.TestCase):
    """`/status` renders queue health, and never confuses empty with unknown."""

    def _status(self, payload, mode="serverless"):
        with mock.patch.object(queue_tool, "_run", return_value=payload), \
                mock.patch.object(queue_tool.tg_api, "check_flood_cooldown",
                                  return_value={"cooling": False}), \
                mock.patch.object(queue_tool.transcript, "get_history",
                                  return_value=[]):
            return queue_tool._status_text({"mode": mode}, "app1", 7)

    def test_empty_queue_reports_none_not_unknown(self):
        text = self._status({"rows": 0, "abandoned": 0, "oldest_created_at": None})
        self.assertIn("oldest_age: none", text)
        self.assertIn("abandoned: 0", text)

    def test_older_deploy_reports_unknown(self):
        text = self._status({"rows": 3})
        self.assertIn("oldest_age: unknown", text)
        self.assertIn("abandoned: unknown", text)

    def test_live_rows_report_the_age_in_seconds(self):
        text = self._status({"rows": 2, "abandoned": 1,
                             "oldest_created_at": int(time.time()) - 42})
        self.assertIn("queue: 2", text)
        self.assertIn("abandoned: 1", text)
        self.assertRegex(text, r"oldest_age: 4[0-9]s")

    def test_status_lines_renders_sentinels_and_unknowns(self):
        text = queue_msgs.status_lines("serverless", 0, None, "none",
                                       "flood: clear", 0)
        self.assertIn("oldest_age: none", text)     # sentinel, not "nones"
        self.assertIn("abandoned: unknown", text)   # absent field

    def test_fallback_mode_reports_zero_abandoned(self):
        # getUpdates has no lease, so nothing can be abandoned there and
        # the count is truthful rather than unknown.
        with mock.patch.object(queue_tool.telegram, "get_updates",
                               return_value=[]), \
                mock.patch.object(queue_tool.tg_api, "check_flood_cooldown",
                                  return_value={"cooling": False}), \
                mock.patch.object(queue_tool.transcript, "get_history",
                                  return_value=[]):
            text = queue_tool._status_text({"mode": "getupdates"}, "app1", 7)
        self.assertIn("queue: 0", text)
        self.assertIn("abandoned: 0", text)
        self.assertIn("oldest_age: unknown", text)

    def test_status_command_is_answered_and_acked(self):
        row = {"update_id": 9,
               "body": {"update_id": 9, "message": {
                   "message_id": 9, "date": 1, "text": "/status",
                   "chat": {"id": 7}, "from": {"id": 7}}},
               "placeholder_message_id": None}
        sent, acked = [], []
        with mock.patch.object(queue_tool, "_run",
                               return_value={"rows": 0, "abandoned": 0,
                                             "oldest_created_at": None}), \
                mock.patch.object(queue_tool, "_ack",
                                  side_effect=lambda s, a, ids, **kw: acked.extend(ids)), \
                mock.patch.object(queue_tool.tg_api, "check_flood_cooldown",
                                  return_value={"cooling": False}), \
                mock.patch.object(queue_tool.transcript, "get_history",
                                  return_value=[]), \
                mock.patch.object(telegram, "send_message",
                                  side_effect=lambda chat, text, **kw: sent.append(text)):
            remaining, handled = queue_tool._handle_commands(
                {"mode": "serverless"}, "app1", [row], {7})
        self.assertEqual(remaining, [])
        self.assertEqual(handled, 1)
        self.assertEqual(acked, [9])
        self.assertIn("oldest_age: none", sent[0])


class QueueCliFallbackTests(unittest.TestCase):
    """getUpdates mode has no lease, but still reports the new fields."""

    def _run_cli(self, fn, *args):
        out = io.StringIO()
        with mock.patch.object(queue_tool, "_load_state",
                               return_value={"mode": "getupdates"}), \
                mock.patch.object(queue_tool.telegram, "get_updates",
                                  return_value=[1, 2]), \
                contextlib.redirect_stdout(out):
            fn(*args)
        return json.loads(out.getvalue().strip())

    def test_release_reports_zero_abandoned(self):
        payload = self._run_cli(queue_tool.cmd_release, "app1", ["5"])
        self.assertEqual(payload["released"], 0)
        self.assertEqual(payload["abandoned"], 0)

    def test_count_reports_abandoned_and_oldest(self):
        payload = self._run_cli(queue_tool.cmd_count, "app1")
        self.assertEqual(payload["rows"], 2)
        self.assertEqual(payload["abandoned"], 0)
        self.assertIsNone(payload["oldest_created_at"])


class CommandsCliTests(unittest.TestCase):
    @staticmethod
    def _scope_of(call):
        args, kwargs = call
        if "scope" in kwargs:
            return kwargs["scope"]["type"]
        return args[-1]["type"] if args and isinstance(args[-1], dict) else None

    def _main(self, op, calls):
        recorder = mock.MagicMock(
            side_effect=lambda *a, **kw: calls.append((a, kw)) or {"ok": True})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["commands.py", op]), \
                mock.patch.object(commands_cli.telegram, "set_my_commands", recorder), \
                mock.patch.object(commands_cli.telegram, "get_my_commands", recorder), \
                mock.patch.object(commands_cli.telegram, "delete_my_commands", recorder), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = 0
            try:
                commands_cli.main()
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_sync_sends_both_scopes_with_registry_names(self):
        calls = []
        code, printed, _ = self._main("sync", calls)
        self.assertEqual(code, 0)
        self.assertEqual([self._scope_of(c) for c in calls],
                         ["default", "all_group_chats"])
        for args, _kw in calls:
            names = [c["command"] for c in args[0]]
            self.assertEqual(names, list(COMMAND_NAMES))
            for c in args[0]:
                self.assertLessEqual(len(c["description"]), 60)
        self.assertTrue(json.loads(printed)["ok"])

    def test_list_and_delete_use_both_scopes(self):
        for op in ("list", "delete"):
            calls = []
            code, _, _ = self._main(op, calls)
            self.assertEqual(code, 0, op)
            self.assertEqual([self._scope_of(c) for c in calls],
                             ["default", "all_group_chats"])

    def test_api_failure_exits_one_with_json(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["commands.py", "sync"]), \
                mock.patch.object(commands_cli.telegram, "set_my_commands",
                                  side_effect=RuntimeError("HTTP 401: denied")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                commands_cli.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(err.getvalue())["ok"], False)

    def test_registry_menu_shape(self):
        menu = command_menu()
        self.assertEqual([c["command"] for c in menu], list(COMMAND_NAMES))
        self.assertTrue(all(set(c) == {"command", "description"} for c in menu))


if __name__ == "__main__":
    unittest.main()
