#!/usr/bin/env python3
"""Execute tgcloud/handlers/message.js and tgcloud/lib/gates.js under Node.

Proves the arrival wiring end to end: the instant bubble in a DM, the
silent queue in a group, forum-thread routing on every send, the null
placeholder when the bubble send fails, bubble deletion when the queue
write fails or the update was already queued. Stdlib only.
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HANDLER_HARNESS = r'''
import { pathToFileURL } from 'node:url';

const seen = new Set();
const inserted = [];
const sent = [];
const actions = [];
const notices = [];
const deleted = [];
const out = {};
let failBubble = false;
let failInsert = false;
let nextBubble = 554;

globalThis.__api = {
  sendChatAction: async (p) => { actions.push(p); return true; },
  sendMessage: async (p) => {
    if (p.text.startsWith('\u23f3')) {
      if (failBubble) throw Object.assign(new Error('bubble down'), { code: 400 });
      const id = ++nextBubble;
      sent.push({ ...p, message_id: id });
      return { message_id: id };
    }
    notices.push(p);
    return { message_id: 900 };
  },
  deleteMessage: async (p) => { deleted.push(p); return true; },
};
globalThis.__dbAdapter = {
  async run(sql, params) {
    if (/INTO updates/i.test(sql)) {
      if (failInsert) throw new Error('db down');
      if (seen.has(params[':id'])) return { rowsAffected: 0, rows: [] };
      seen.add(params[':id']);
      inserted.push(params);
      return { rowsAffected: 1, rows: [] };
    }
    return { rowsAffected: 0, rows: [] };
  },
  async all(sql) {
    if (/FROM config/i.test(String(sql))) {
      return [
        { key: 'owner_chat_id', value: '42' },
        { key: 'bot_username', value: 'bridge_bot' },
        { key: 'allowed_group_ids', value: '[-1001]' },
      ];
    }
    return [];
  },
  async get() { return null; },
};

const { default: handler } = await import(pathToFileURL(process.argv[2]).href);
const dm = {
  message_id: 1, date: 1, text: 'hi',
  chat: { id: 42, type: 'private' }, from: { id: 42 },
};
const group = (text, threadId) => ({
  message_id: 2, date: 2, text,
  chat: { id: -1001, type: 'supergroup' },
  from: { id: 42, username: 'owner' },
  ...(threadId ? { message_thread_id: threadId } : {}),
});
const run = (msg, updateId) => handler({ ...msg }, { update: { update_id: updateId, message: msg } });

await run(dm, 101);
out.bubble_text = sent[0] && sent[0].text;
out.first_placeholder = inserted[0] && inserted[0][':ph'];
out.first_status = inserted[0] && inserted[0][':status'];
out.first_bubble_id = sent[0] && sent[0].message_id;
out.dm_action = actions[0];

failBubble = true;
await run({ ...dm }, 102);
out.null_placeholder = inserted[1] && inserted[1][':ph'];
out.inserted_after_null = inserted.length;

failBubble = false;
failInsert = true;
await run({ ...dm }, 103).catch(() => {});
out.insert_error_notice = notices[0] && notices[0].text;

failInsert = false;
await run({ ...dm }, 101);
out.redelivery_bubble_id = sent[sent.length - 1] && sent[sent.length - 1].message_id;
out.inserted_after_redelivery = inserted.length;
out.deleted_ids = deleted.map((p) => p.message_id);

const beforeGroup = { actions: actions.length, sent: sent.length, inserted: inserted.length };
await run(group('@bridge_bot what is this', 77), 104);
out.group_action = actions[actions.length - 1];
out.group_bubbles = sent.length - beforeGroup.sent;
out.group_placeholder = inserted[inserted.length - 1] && inserted[inserted.length - 1][':ph'];
out.group_inserted = inserted.length - beforeGroup.inserted;

const beforeSilent = { actions: actions.length, inserted: inserted.length };
await run(group('just chatting', 78), 105);
out.silent_actions = actions.length - beforeSilent.actions;
out.silent_inserted = inserted.length - beforeSilent.inserted;

// An unlisted group: the owner's mention enrolls it (tested in
// test_auto_enroll.py); a stranger's mention must not.
const beforeOther = { inserted: inserted.length, actions: actions.length };
const stranger = { ...group('@bridge_bot hi', 79), from: { id: 900, username: 'stranger' } };
await run({ ...stranger, chat: { id: -3003, type: 'supergroup' } }, 106);
out.unlisted_inserted = inserted.length - beforeOther.inserted;
out.unlisted_actions = actions.length - beforeOther.actions;

console.log(JSON.stringify(out));
'''

GATES_HARNESS = r'''
import { pathToFileURL } from 'node:url';
const { isAllowedMessage } = await import(pathToFileURL(process.argv[2]).href);
const settings = {
  ownerChatId: 42, botUsername: 'bridge_bot', allowedGroupIds: [-1001],
};
const at = (over) => ({ chat: { id: -1001, type: 'supergroup' }, from: { id: 42 }, ...over });
const cases = {
  dmOwner: { chat: { id: 42, type: 'private' }, from: { id: 42 } },
  dmStranger: { chat: { id: 7, type: 'private' }, from: { id: 7 } },
  groupOwnerNoMention: at({ text: 'hello room' }),
  groupOwnerMention: at({ text: 'hey @bridge_bot' }),
  groupCaptionMention: at({ caption: 'look @bridge_bot', photo: [{}] }),
  groupCommandToBot: at({ text: '/status@bridge_bot' }),
  groupReplyToBot: at({ text: 'yes', reply_to_message: { from: { username: 'bridge_bot' } } }),
  groupReplyToHuman: at({ text: 'yes', reply_to_message: { from: { username: 'someone' } } }),
  groupOtherBotNoMention: at({ from: { id: 9, is_bot: true, username: 'other_bot' }, text: 'ping' }),
  groupOtherBotMention: at({ from: { id: 9, is_bot: true, username: 'other_bot' }, text: '@bridge_bot ping' }),
  unlistedGroup: { chat: { id: -2002, type: 'supergroup' }, from: { id: 42 }, text: '@bridge_bot hi' },
  channel: { chat: { id: -1001, type: 'channel' }, from: { id: 42 }, text: '@bridge_bot hi' },
};
const out = {};
for (const [name, message] of Object.entries(cases)) {
  out[name] = isAllowedMessage(message, settings);
}
console.log(JSON.stringify(out));
'''


def _run_node(loader_source, harness_source, harness_name, script_path):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the javascript harnesses")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "stub-db.mjs").write_text(
            "export function sql(strings, ...values) {\n"
            "  return strings.reduce((out, part, i) => out + part +"
            " (i < values.length ? String(values[i]) : ''), '');\n"
            "}\n"
            "export default globalThis.__dbAdapter;\n"
        )
        (d / "stub-sdk.mjs").write_text(
            "export const api = globalThis.__api;\n"
            "export class EndpointError extends Error {}\n"
        )
        if loader_source:
            loader = d / "loader.mjs"
            loader.write_text(loader_source.replace("__STUB_DIR__", str(d)))
            prefix = [node, "--experimental-loader", str(loader)]
        else:
            prefix = [node]
        harness = d / harness_name
        harness.write_text(harness_source)
        proc = subprocess.run(
            prefix + [str(harness), str(script_path)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"{harness_name} failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


_STUB_LOADER = (
    "import { pathToFileURL } from 'node:url';\n"
    "export async function resolve(specifier, context, next) {\n"
    "  const map = {"
    " 'sdk': '__STUB_DIR__/stub-sdk.mjs',"
    " 'sdk/db': '__STUB_DIR__/stub-db.mjs' };\n"
    "  if (specifier in map) {\n"
    "    return { url: pathToFileURL(map[specifier]).href, shortCircuit: true };\n"
    "  }\n"
    "  return next(specifier, context);\n"
    "}\n"
)


class HandlerArrivalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_node(_STUB_LOADER, HANDLER_HARNESS, "harness.mjs",
                            ROOT / "tgcloud" / "handlers" / "message.js")

    def test_dm_bubble_and_placeholder(self):
        self.assertEqual(self.out["bubble_text"], "⏳ Queued for Muse...")
        self.assertEqual(self.out["first_placeholder"], self.out["first_bubble_id"])
        self.assertEqual(self.out["first_status"], "pending")

    def test_failed_bubble_still_queues(self):
        self.assertEqual(self.out["inserted_after_null"], 2)
        self.assertIsNone(self.out["null_placeholder"])

    def test_failed_insert_deletes_bubble_and_notices(self):
        self.assertEqual(self.out["deleted_ids"][0], self.out["first_bubble_id"] + 1)
        self.assertIn("couldn't queue", self.out["insert_error_notice"])

    def test_redelivery_deletes_duplicate_bubble(self):
        self.assertEqual(self.out["inserted_after_redelivery"], 2)
        self.assertEqual(self.out["deleted_ids"][-1], self.out["redelivery_bubble_id"])

    def test_group_queues_silently_in_thread(self):
        self.assertEqual(self.out["group_bubbles"], 0)
        self.assertIsNone(self.out["group_placeholder"])
        self.assertEqual(self.out["group_inserted"], 1)
        self.assertEqual(self.out["group_action"]["message_thread_id"], 77)
        self.assertEqual(self.out["group_action"]["action"], "typing")

    def test_group_without_mention_is_ignored(self):
        self.assertEqual(self.out["silent_inserted"], 0)
        self.assertEqual(self.out["silent_actions"], 0)

    def test_stranger_mention_in_unlisted_group_is_ignored(self):
        self.assertEqual(self.out["unlisted_inserted"], 0)
        self.assertEqual(self.out["unlisted_actions"], 0)


class GroupGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_node(None, GATES_HARNESS, "gates.mjs",
                            ROOT / "tgcloud" / "lib" / "gates.js")

    def test_private_chat_keeps_owner_rule(self):
        self.assertTrue(self.out["dmOwner"])
        self.assertFalse(self.out["dmStranger"])

    def test_group_owner_without_mention_is_rejected(self):
        self.assertFalse(self.out["groupOwnerNoMention"])

    def test_group_mentions_are_accepted(self):
        self.assertTrue(self.out["groupOwnerMention"])
        self.assertTrue(self.out["groupCaptionMention"])
        self.assertTrue(self.out["groupCommandToBot"])

    def test_group_reply_to_bot_is_accepted(self):
        self.assertTrue(self.out["groupReplyToBot"])
    def test_other_bot_must_address_this_bot(self):
        self.assertFalse(self.out["groupOtherBotNoMention"])
        self.assertTrue(self.out["groupOtherBotMention"])

    def test_unlisted_group_and_channels_are_rejected(self):
        self.assertFalse(self.out["unlistedGroup"])
        self.assertFalse(self.out["channel"])


if __name__ == "__main__":
    unittest.main()
