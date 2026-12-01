#!/usr/bin/env python3
"""Execute tgcloud/handlers/message.js under Node with stubbed `sdk`.

Proves the arrival wiring end to end: the handler sends the instant
placeholder bubble, stores its `message_id` on the queued row through the
real `lib/queue.js`, degrades to a null placeholder when the bubble send
fails, deletes the bubble before the error notice when the queue write
fails, and deletes it when a redelivered update is not inserted. Stdlib
only.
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
const notices = [];
const deleted = [];
const out = {};
let failBubble = false;
let failInsert = false;
let nextBubble = 554;
globalThis.__api = {
  sendChatAction: async () => {},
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
      return [{ key: 'owner_chat_id', value: '42' }];
    }
    return [];
  },
  async get() { return null; },
};

const { default: handler } = await import(pathToFileURL(process.argv[2]).href);
const message = {
  message_id: 1, date: 1, text: 'hi',
  chat: { id: 42, type: 'private' }, from: { id: 42 },
};
const run = (updateId) => handler({ ...message }, { update: { update_id: updateId, message } });

await run(101);
out.bubble_text = sent[0] && sent[0].text;
out.first_placeholder = inserted[0] && inserted[0][':ph'];
out.first_status = inserted[0] && inserted[0][':status'];
out.first_bubble_id = sent[0] && sent[0].message_id;

failBubble = true;
await run(102);
out.null_placeholder = inserted[1] && inserted[1][':ph'];

failBubble = false;
failInsert = true;
await run(103).catch(() => {});
out.insert_error_notice = notices[0] && notices[0].text;

failInsert = false;
await run(101);
out.redelivery_bubble_id = sent[sent.length - 1] && sent[sent.length - 1].message_id;
out.inserted_count = inserted.length;
out.deleted_ids = deleted.map((p) => p.message_id);
console.log(JSON.stringify(out));
'''


def _run_handler_harness():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the handler test")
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
        loader = d / "loader.mjs"
        loader.write_text(
            "import { pathToFileURL } from 'node:url';\n"
            "const stubs = {"
            f" 'sdk': pathToFileURL({json.dumps(str(d / 'stub-sdk.mjs'))}).href,"
            f" 'sdk/db': pathToFileURL({json.dumps(str(d / 'stub-db.mjs'))}).href"
            " };\n"
            "export async function resolve(specifier, context, next) {\n"
            "  if (specifier in stubs) return { url: stubs[specifier], shortCircuit: true };\n"
            "  return next(specifier, context);\n"
            "}\n"
        )
        (d / "harness.mjs").write_text(HANDLER_HARNESS)
        handler = ROOT / "tgcloud" / "handlers" / "message.js"
        proc = subprocess.run(
            [node, "--experimental-loader", str(loader), str(d / "harness.mjs"), str(handler)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"handler harness failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class HandlerPlaceholderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_handler_harness()

    def test_handler_sends_instant_bubble(self):
        self.assertEqual(self.out["bubble_text"], "⏳ Queued for Muse...")

    def test_placeholder_id_reaches_the_queue_row(self):
        self.assertEqual(self.out["first_placeholder"], self.out["first_bubble_id"])
        self.assertEqual(self.out["first_status"], "pending")

    def test_failed_bubble_still_queues_with_null_placeholder(self):
        self.assertEqual(self.out["inserted_count"], 2)
        self.assertIsNone(self.out["null_placeholder"])

    def test_failed_queue_write_deletes_the_bubble(self):
        first = self.out["first_bubble_id"]
        self.assertEqual(self.out["deleted_ids"][0], first + 1)
        self.assertIn("couldn't queue", self.out["insert_error_notice"])

    def test_redelivered_update_deletes_its_duplicate_bubble(self):
        self.assertEqual(self.out["inserted_count"], 2)
        self.assertEqual(self.out["deleted_ids"][-1], self.out["redelivery_bubble_id"])


if __name__ == "__main__":
    unittest.main()
