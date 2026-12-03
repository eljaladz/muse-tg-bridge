#!/usr/bin/env python3
"""Forum-thread, bot-header, and payload-targeting tests. Stdlib only."""
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import tg_client  # noqa: E402
import queue_scope  # noqa: E402

import tg_media  # noqa: E402
import tg_outbound  # noqa: E402
import telegram  # noqa: E402
import transcript  # noqa: E402

_spec = importlib.util.spec_from_file_location("queue_tool_threads",
                                              SCRIPTS / "queue.py")
queue_tool = importlib.util.module_from_spec(_spec)
sys.modules["queue_tool_threads"] = queue_tool
_spec.loader.exec_module(queue_tool)


def _row(update_id, chat_id, text="hi", thread_id=None, sender=None, msg_id=None,
         photo=False, date=100):
    msg = {"chat": {"id": chat_id}, "date": date, "text": text,
           "message_id": msg_id if msg_id is not None else update_id}
    if photo:
        msg.pop("text", None)
        msg["photo"] = [{"file_id": "p"}]
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    if sender is not None:
        msg["from"] = sender
    return {"update_id": update_id,
            "body": {"update_id": update_id, "message": msg},
            "placeholder_message_id": None}


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        for patcher in (
            mock.patch.object(transcript, "TRANSCRIPT_DIR", self.tmp / "transcripts"),
            mock.patch.object(tg_outbound, "OUTGOING", self.tmp / "outgoing"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class BotHeaderTests(TempCase):
    def test_bot_sender_gets_recipient_header(self):
        row = _row(1, -1001, sender={"id": 9, "is_bot": True, "username": "debyagenticbot"})
        task = queue_tool._coalesce([row])[0]
        self.assertEqual(task["reply_header"], "to: @debyagenticbot\n\n")

    def test_human_sender_has_no_header(self):
        row = _row(1, -1001, sender={"id": 7, "username": "owner"})
        self.assertEqual(queue_tool._coalesce([row])[0]["reply_header"], "")

    def test_bot_without_username_has_no_header(self):
        row = _row(1, -1001, sender={"id": 9, "is_bot": True})
        self.assertEqual(queue_tool._coalesce([row])[0]["reply_header"], "")


class ThreadTaskTests(TempCase):
    def test_task_carries_thread_and_reply_target(self):
        row = _row(1, -1001, thread_id=77, msg_id=500)
        task = queue_tool._coalesce([row])[0]
        self.assertEqual(task["thread_id"], 77)
        self.assertEqual(task["reply_to_id"], 500)

    def test_task_history_is_per_thread(self):
        transcript.append_turn(-1001, "user", "room history")
        transcript.append_turn(-1001, "user", "topic history", thread_id=77)
        task = queue_tool._coalesce([_row(1, -1001, thread_id=77)])[0]
        texts = [rec["text"] for rec in task["history"]]
        self.assertEqual(texts, ["topic history"])

    def test_duplicate_bubble_cleanup_uses_thread_chat(self):
        first = _row(1, -1001, thread_id=77)
        second = _row(2, -1001, thread_id=77)
        first["body"]["message"]["media_group_id"] = "g1"
        second["body"]["message"]["media_group_id"] = "g1"
        first["placeholder_message_id"] = 111
        second["placeholder_message_id"] = 222
        with mock.patch.object(telegram, "delete_message") as drop:
            task = queue_tool._coalesce([first, second])[0]
        self.assertEqual(task["update_ids"], [1, 2])
        self.assertEqual(task["placeholder_message_id"], 111)
        drop.assert_called_once_with(-1001, 222)

    def test_different_threads_do_not_coalesce(self):
        rows = [_row(1, -1001, text="look", thread_id=77),
                _row(2, -1001, thread_id=78, photo=True, date=105)]
        tasks = queue_tool._coalesce(rows)
        self.assertEqual(len(tasks), 2)
        self.assertEqual([t["thread_id"] for t in tasks], [77, 78])

    def test_same_thread_still_coalesces(self):
        rows = [_row(1, -1001, text="look", thread_id=77),
                _row(2, -1001, thread_id=77, photo=True, date=105)]
        tasks = queue_tool._coalesce(rows)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["thread_id"], 77)


class ThreadTranscriptTests(TempCase):
    def test_threads_have_separate_files(self):
        transcript.append_turn(-1001, "user", "room")
        transcript.append_turn(-1001, "user", "topic", thread_id=77)
        self.assertTrue((transcript.TRANSCRIPT_DIR / "-1001.jsonl").is_file())
        self.assertTrue((transcript.TRANSCRIPT_DIR / "-1001_77.jsonl").is_file())
        self.assertEqual([r["text"] for r in transcript.get_history(-1001)], ["room"])
        self.assertEqual([r["text"] for r in transcript.get_history(-1001, thread_id=77)],
                         ["topic"])

    def test_clear_only_touches_the_thread(self):
        transcript.append_turn(-1001, "user", "room")
        transcript.append_turn(-1001, "user", "topic", thread_id=77)
        transcript.clear_history(-1001, thread_id=77)
        self.assertEqual(transcript.get_history(-1001, thread_id=77), [])
        self.assertEqual(len(transcript.get_history(-1001)), 1)

    def test_new_command_clears_only_its_thread(self):
        transcript.append_turn(-1001, "user", "room")
        transcript.append_turn(-1001, "user", "topic", thread_id=77)
        row = _row(5, -1001, text="/new", thread_id=77)
        with mock.patch.object(queue_tool, "_ack"), \
                mock.patch.object(telegram, "send_message"):
            queue_tool._handle_commands({"mode": "serverless"}, "app1", [row], {-1001})
        self.assertEqual(transcript.get_history(-1001, thread_id=77), [])
        self.assertEqual(len(transcript.get_history(-1001)), 1)


class GroupScopeSettingsTests(TempCase):
    def test_allowed_groups_are_cached_from_settings(self):
        state = {"mode": "serverless"}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"allowed_group_ids": [-1001, "-1002"]}), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(queue_tool._allowed_group_ids("app1", state), [-1001, -1002])
        self.assertEqual(state["allowed_group_ids"], [-1001, -1002])

    def test_unreachable_settings_report_unknown_scope(self):
        state = {"mode": "serverless"}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_scope, "save_state") as save:
            self.assertIsNone(queue_tool._allowed_group_ids("app1", state))
        self.assertNotIn("allowed_group_ids", state)
        save.assert_not_called()

    def test_missing_group_setting_reports_unknown_scope(self):
        state = {"mode": "serverless"}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"owner_chat_id": 7}), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertIsNone(queue_tool._allowed_group_ids("app1", state))


class PayloadTests(TempCase):
    def _payload(self, fn, *args, **kwargs):
        with mock.patch.object(tg_outbound, "api",
                               return_value={"ok": True, "result": {}}) as api:
            fn(*args, **kwargs)
        return api.call_args.args[0], api.call_args.args[1]

    def test_send_message_targets_topic_and_reply(self):
        method, payload = self._payload(tg_outbound.send_message, -1001, "hi",
                                        None, 77, 500)
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["message_thread_id"], 77)
        self.assertEqual(payload["reply_to_message_id"], 500)

    def test_chat_action_targets_topic(self):
        method, payload = self._payload(tg_outbound.send_chat_action, -1001,
                                        "typing", 77)
        self.assertEqual(method, "sendChatAction")
        self.assertEqual(payload["message_thread_id"], 77)

    def test_rich_message_targets_topic(self):
        method, payload = self._payload(tg_outbound.send_rich_message, -1001,
                                        {"html": "<b>x</b>"}, 77, 500)
        self.assertEqual(method, "sendRichMessage")
        self.assertEqual(payload["message_thread_id"], 77)
        self.assertEqual(payload["reply_to_message_id"], 500)

    def test_smart_send_routes_a_table_through_rich_with_topic(self):
        table = "| Tool | Cost |\n|---|---|\n| queue | free |"
        with mock.patch.object(tg_outbound, "send_rich_message",
                               return_value={"message_id": 1}) as rich, \
                mock.patch.object(tg_outbound, "send_message") as send:
            out = tg_outbound.send_smart(-1001, table, None, 77, 500)
        self.assertEqual(out["method"], "rich_message")
        rich.assert_called_once_with(-1001, {"markdown": table}, 77, 500)
        send.assert_not_called()

    def test_smart_send_replies_only_on_first_chunk(self):
        text = "\n\n".join("z" * 3200 for _ in range(2))
        with mock.patch.object(tg_outbound, "send_rich_message",
                               side_effect=RuntimeError("rich rejected")), \
                mock.patch.object(tg_outbound, "send_message",
                                  return_value={"message_id": 1}) as send, \
                contextlib.redirect_stderr(io.StringIO()):
            out = tg_outbound.send_smart(-1001, text, None, 77, 500)
        self.assertEqual(out["method"], "chunks")
        self.assertEqual(send.call_args_list[0].args[3:], (77, 500))
        self.assertEqual(send.call_args_list[1].args[3:], (77, None))

    def test_document_upload_targets_topic(self):
        path = self.tmp / "f.txt"
        path.write_text("x")
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"ok":true,"result":{}}'

        def fake_urlopen(req, timeout=0):
            captured["body"] = req.data
            return _Resp()

        with mock.patch.object(tg_media, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen", fake_urlopen):
            tg_media.send_file(-1001, "document", str(path), "cap", 77, 500)
        body = captured["body"]
        self.assertIn(b'name="message_thread_id"', body)
        self.assertIn(b'name="reply_to_message_id"', body)
        self.assertIn(b"\r\n\r\n77\r\n", body)
        self.assertIn(b"\r\n\r\n500\r\n", body)


class GroupScopeRefreshTests(TempCase):
    def test_new_enrollment_is_picked_up_without_restart(self):
        state = {"mode": "serverless", "allowed_group_ids": [-1001]}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"allowed_group_ids": [-1001, -1002]}), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(queue_tool._allowed_group_ids("app1", state), [-1001, -1002])
        self.assertEqual(state["allowed_group_ids"], [-1001, -1002])

    def test_unreachable_settings_fall_back_to_cache(self):
        state = {"mode": "serverless", "allowed_group_ids": [-1001]}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(queue_tool._allowed_group_ids("app1", state), [-1001])

    def test_getupdates_mode_uses_the_cached_scope(self):
        state = {"mode": "getupdates", "allowed_group_ids": [-1001]}
        with mock.patch.object(queue_scope, "serverless_settings") as settings:
            self.assertEqual(queue_tool._allowed_group_ids(None, state), [-1001])
        settings.assert_not_called()

    def test_getupdates_mode_without_cache_is_unknown(self):
        self.assertIsNone(
            queue_tool._allowed_group_ids(None, {"mode": "getupdates"}))

if __name__ == "__main__":
    unittest.main()
