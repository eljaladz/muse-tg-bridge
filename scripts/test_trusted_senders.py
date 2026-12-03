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
import queue_scope  # noqa: E402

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
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"trusted_sender_ids": [BOT_PEER]}), \
                mock.patch.object(queue_scope, "save_state") as save:
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])
        self.assertEqual(state["trusted_sender_ids"], [BOT_PEER])
        save.assert_called_once()

    def test_trusted_ids_requery_each_run(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"trusted_sender_ids": [BOT_PEER, 902]}), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER, 902])

    def test_malformed_ids_report_unknown(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value={"trusted_sender_ids": ["not-a-number"]}), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])

    def test_unreachable_settings_fall_back_to_cache(self):
        state = {"mode": "serverless", "trusted_sender_ids": [BOT_PEER]}
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertEqual(
                queue_tool._trusted_sender_ids("app1", state), [BOT_PEER])

    def test_no_cache_and_unreachable_settings_is_unknown(self):
        with mock.patch.object(queue_scope, "serverless_settings",
                               return_value=None), \
                mock.patch.object(queue_scope, "save_state"):
            self.assertIsNone(
                queue_tool._trusted_sender_ids("app1", {"mode": "serverless"}))


class TaskRoleTests(Case):
    def _task(self, sender, owner_id=OWNER, trusted=()):
        trusted = None if trusted is None else list(trusted)
        return queue_tool._coalesce([_row(1, -1001, sender)], owner_id,
                                    trusted)[0]

    def test_owner_dm_is_the_owner_role(self):
        task = self._task({"id": OWNER, "username": "owner"}, trusted=[BOT_PEER])
        self.assertEqual(task["sender_role"], "owner")
        self.assertTrue(task["sender_trusted"])
        self.assertFalse(task["sender_is_bot"])

    def test_owner_in_a_group_is_the_owner_role(self):
        # chat id differs from the sender id; the role compares from.id
        row = _row(1, -1001, {"id": OWNER, "username": "owner"})
        task = queue_tool._coalesce([row], OWNER, [])[0]
        self.assertEqual(task["chat_id"], -1001)
        self.assertEqual(task["sender_role"], "owner")
        self.assertTrue(task["sender_trusted"])

    def test_listed_bot_is_trusted_bot(self):
        task = self._task(_bot(BOT_PEER), trusted=[BOT_PEER])
        self.assertEqual(task["sender_id"], BOT_PEER)
        self.assertEqual(task["sender_role"], "trusted_bot")
        self.assertTrue(task["sender_trusted"])
        self.assertTrue(task["sender_is_bot"])

    def test_unlisted_bot_is_a_relay(self):
        task = self._task(_bot(STRANGER_BOT), trusted=[BOT_PEER])
        self.assertEqual(task["sender_role"], "bot_relay")
        self.assertFalse(task["sender_trusted"])
        self.assertTrue(task["sender_is_bot"])

    def test_human_non_owner_is_a_guest(self):
        task = self._task({"id": 777, "username": "human"})
        self.assertEqual(task["sender_role"], "guest")
        self.assertFalse(task["sender_trusted"])

    def test_human_listed_in_trusted_ids_stays_a_guest(self):
        # the allowlist vouches for bots only
        task = self._task({"id": 777, "username": "human"}, trusted=[777])
        self.assertEqual(task["sender_role"], "guest")
        self.assertFalse(task["sender_trusted"])

    def test_unresolved_owner_never_yields_the_owner_role(self):
        human = self._task({"id": OWNER, "username": "owner"}, owner_id=None)
        self.assertEqual(human["sender_role"], "guest")
        self.assertFalse(human["sender_trusted"])
        bot = self._task(_bot(BOT_PEER), owner_id=None, trusted=[BOT_PEER])
        self.assertEqual(bot["sender_role"], "trusted_bot")

    def test_unresolved_trusted_list_admits_no_bot(self):
        task = self._task(_bot(BOT_PEER), trusted=None)
        self.assertEqual(task["sender_role"], "bot_relay")
        self.assertFalse(task["sender_trusted"])

    def test_senderless_message_yields_null_sender(self):
        row = _row(1, -1001, {})
        row["body"]["message"].pop("from")
        task = queue_tool._coalesce([row], OWNER, [BOT_PEER])[0]
        self.assertIsNone(task["sender_id"])
        self.assertEqual(task["sender_role"], "guest")
        self.assertFalse(task["sender_trusted"])

    def test_senders_do_not_share_a_task(self):
        # A burst mixing senders must not inherit one sender's trust.
        rows = [_row(1, -1001, _bot(BOT_PEER)),
                _row(2, -1001, {"id": 777, "username": "human"}, text="look"),
                _row(3, -1001, {"id": 777, "username": "human"})]
        rows[2]["body"]["message"].pop("text")
        rows[2]["body"]["message"]["photo"] = [{"file_id": "p"}]
        rows[2]["body"]["message"]["date"] = 105
        tasks = queue_tool._coalesce(rows, OWNER, [BOT_PEER])
        self.assertEqual(len(tasks), 2)
        self.assertEqual([t["sender_role"] for t in tasks],
                         ["trusted_bot", "guest"])
        self.assertEqual([t["sender_trusted"] for t in tasks], [True, False])


class ReadPathTests(Case):
    def _read(self, sender, owner_id=OWNER, trusted=(BOT_PEER,)):
        rows = [{"update_id": 1,
                 "body": json.dumps(_row(1, -1001, sender)["body"]),
                 "placeholder_message_id": None}]
        state = {"mode": "serverless"}
        with mock.patch.object(queue_tool, "_run", return_value={"rows": rows}), \
                mock.patch.object(queue_tool, "_owner_chat_id",
                                  return_value=owner_id), \
                mock.patch.object(queue_tool, "_allowed_group_ids",
                                  return_value=[-1001]), \
                mock.patch.object(queue_tool, "_trusted_sender_ids",
                                  return_value=list(trusted)), \
                mock.patch.object(queue_scope, "save_state"):
            return queue_tool._serverless_read(state, "app1")["rows"][0]

    def test_serverless_read_marks_a_listed_bot(self):
        task = self._read(_bot(BOT_PEER))
        self.assertEqual(task["sender_role"], "trusted_bot")
        self.assertTrue(task["sender_trusted"])
        self.assertTrue(task["sender_is_bot"])
        self.assertEqual(task["sender_id"], BOT_PEER)

    def test_serverless_read_marks_the_owner(self):
        # the owner is the bug being fixed: a DM from them is authorized
        task = self._read({"id": OWNER, "username": "owner"})
        self.assertEqual(task["sender_role"], "owner")
        self.assertTrue(task["sender_trusted"])


if __name__ == "__main__":
    unittest.main()
