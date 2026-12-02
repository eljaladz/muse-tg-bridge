#!/usr/bin/env python3
"""Trusted-sender allowlist tests for the poller. Stdlib only.

Covers the resolve-and-cache discipline of `_trusted_sender_ids` and the
`sender_id` / `sender_trusted` fields every task carries. The allowlist
grants operator parity (see docs/cron-task.md); nothing here talks to
Telegram, so the serverless settings call is mocked.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import transcript  # noqa: E402

_spec = importlib.util.spec_from_file_location("queue_tool_trust",
                                              SCRIPTS / "queue.py")
queue_tool = importlib.util.module_from_spec(_spec)
sys.modules["queue_tool_trust"] = queue_tool
_spec.loader.exec_module(queue_tool)

OWNER = 42
BOT_PEER = 900
STRANGER_BOT = 901


def _row(update_id, chat_id, sender, text="hello"):
    return {"update_id": update_id,
            "body": {"update_id": update_id,
                     "message": {"message_id": update_id, "date": 100,
                                 "chat": {"id": chat_id}, "from": sender,
                                 "text": text}},
            "placeholder_message_id": None}


def _bot(sender_id):
    return {"id": sender_id, "is_bot": True, "username": f"bot{sender_id}"}


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(transcript, "TRANSCRIPT_DIR",
                                    Path(self._tmp.name) / "transcripts")
        patcher.start()
        self.addCleanup(patcher.stop)


class ResolveTests(Case):
    def test_trusted_ids_cache_from_settings(self):
        state = {"mode": "serverless"}
        with mock.patch.object(queue_tool, "_serverless_settings",
                               return_value={"trusted_sender_ids": [BOT_PEER]}), \
                mock.patch.object(queue_tool, "_save_state") as save:
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])
        self.assertEqual(state["trusted_sender_ids"], [BOT_PEER])
        save.assert_called_once()

    def test_trusted_ids_requery_each_run(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_tool, "_serverless_settings",
                               return_value={"trusted_sender_ids": [BOT_PEER, 902]}), \
                mock.patch.object(queue_tool, "_save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER, 902])

    def test_malformed_ids_report_unknown(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_tool, "_serverless_settings",
                               return_value={"trusted_sender_ids": ["not-a-number"]}), \
                mock.patch.object(queue_tool, "_save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])

    def test_unreachable_settings_fall_back_to_cache(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_tool, "_serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_tool, "_save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])

    def test_no_cache_and_unreachable_settings_is_unknown(self):
        with mock.patch.object(queue_tool, "_serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_tool, "_save_state"):
            self.assertIsNone(
                queue_tool._trusted_sender_ids("app1", {"mode": "serverless"}))


class TaskTrustTests(Case):
    def _task(self, sender, trusted):
        return queue_tool._coalesce([_row(1, -1001, sender)], trusted)[0]

    def test_listed_bot_sender_is_trusted(self):
        task = self._task(_bot(BOT_PEER), [BOT_PEER, 902])
        self.assertEqual(task["sender_id"], BOT_PEER)
        self.assertTrue(task["sender_trusted"])

    def test_unlisted_bot_sender_is_not_trusted(self):
        task = self._task(_bot(STRANGER_BOT), [BOT_PEER])
        self.assertEqual(task["sender_id"], STRANGER_BOT)
        self.assertFalse(task["sender_trusted"])

    def test_owner_is_not_marked_trusted(self):
        # Owner authority is a separate path; the allowlist is only a
        # peer list, so the owner must not appear trusted through it.
        task = self._task({"id": OWNER, "username": "owner"}, [BOT_PEER])
        self.assertEqual(task["sender_id"], OWNER)
        self.assertFalse(task["sender_trusted"])

    def test_human_sender_is_never_trusted(self):
        task = self._task({"id": 777, "username": "human"}, [777])
        self.assertEqual(task["sender_id"], 777)
        self.assertFalse(task["sender_trusted"])

    def test_unknown_allowlist_trusts_nobody(self):
        task = self._task(_bot(BOT_PEER), None)
        self.assertEqual(task["sender_id"], BOT_PEER)
        self.assertFalse(task["sender_trusted"])

    def test_senderless_message_yields_null_sender(self):
        row = _row(1, -1001, {})
        row["body"]["message"].pop("from")
        task = queue_tool._coalesce([row], [BOT_PEER])[0]
        self.assertIsNone(task["sender_id"])
        self.assertFalse(task["sender_trusted"])

    def test_senders_do_not_share_a_task(self):
        # A burst mixing senders must not inherit one sender's trust.
        rows = [_row(1, -1001, _bot(BOT_PEER)),
                _row(2, -1001, {"id": 777, "username": "human"}, text="look"),
                _row(3, -1001, {"id": 777, "username": "human"})]
        rows[2]["body"]["message"].pop("text")
        rows[2]["body"]["message"]["photo"] = [{"file_id": "p"}]
        rows[2]["body"]["message"]["date"] = 105
        tasks = queue_tool._coalesce(rows, [BOT_PEER])
        self.assertEqual(len(tasks), 2)
        self.assertEqual([t["sender_trusted"] for t in tasks], [True, False])


class ReadPathTests(Case):
    def test_serverless_read_marks_the_sender(self):
        rows = [{"update_id": 1,
                 "body": json.dumps(_row(1, -1001, _bot(BOT_PEER))["body"]),
                 "placeholder_message_id": None}]
        state = {"mode": "serverless"}
        with mock.patch.object(queue_tool, "_run", return_value={"rows": rows}), \
                mock.patch.object(queue_tool, "_owner_chat_id", return_value=OWNER), \
                mock.patch.object(queue_tool, "_serverless_settings",
                                  return_value={"allowed_group_ids": [-1001],
                                                "trusted_sender_ids": [BOT_PEER]}), \
                mock.patch.object(queue_tool, "_save_state"):
            out = queue_tool._serverless_read(state, "app1")
        self.assertTrue(out["rows"][0]["sender_trusted"])
        self.assertEqual(out["rows"][0]["sender_id"], BOT_PEER)


if __name__ == "__main__":
    unittest.main()
