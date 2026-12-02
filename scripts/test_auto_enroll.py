#!/usr/bin/env python3
"""Group auto-discovery tests for the tgcloud handlers. Stdlib only.

Runs the real `handlers/my_chat_member.js` and `handlers/message.js` under
Node with `node:sqlite` behind the stub `sdk`, against real `config` and
`updates` tables. The upsert and the JSON round-trip in
`lib/settings.js` are therefore genuinely exercised: the assertions read
back the same rows the handlers wrote.
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

AUTO_ENROLL_HARNESS = r'''
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';

const db = new DatabaseSync(':memory:');
db.exec("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL DEFAULT 0)");
// Mirrors tgcloud/schema.js `updates`; add every new column here too.
db.exec("CREATE TABLE updates (update_id INTEGER PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL DEFAULT 0, placeholder_message_id INTEGER, claimed_at INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)");
const seed = db.prepare('INSERT INTO config (key, value) VALUES (?, ?)');
seed.run('owner_chat_id', '42');
seed.run('bot_username', 'bridge_bot');
seed.run('allowed_group_ids', '[-1001]');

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
globalThis.__dbAdapter = {
  async run(sql, params) {
    const { sql: s, args } = bind(sql, params);
    const info = db.prepare(s).run(...args);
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

globalThis.__api = {
  sendChatAction: async () => true,
  sendMessage: async () => ({ message_id: 1 }),
  deleteMessage: async () => true,
};

const { default: onMember } = await import(pathToFileURL(process.argv[2]).href);
const { default: onMessage } = await import(pathToFileURL(process.argv[3]).href);

const out = {};
const member = (chat, from, status) => ({
  chat, from, new_chat_member: { status }, old_chat_member: { status: 'left' },
});
const allowed = () => JSON.parse(
  db.prepare("SELECT value FROM config WHERE \"key\" = 'allowed_group_ids'").get().value);
const queued = () => db.prepare('SELECT COUNT(*) AS n FROM updates').get().n;
const message = (chat, from, text) => ({ message_id: 5, date: 1, text, chat, from });
const GROUP = { id: -1001, type: 'supergroup' };

// Seed sanity: the row the handlers will rewrite really round-trips.
out.seeded = allowed();

await onMember(member({ id: -4004, type: 'supergroup' }, { id: 42 }, 'member'),
               { update: {} });
out.after_owner_add = allowed();

await onMember(member({ id: -5005, type: 'supergroup' }, { id: 900 }, 'member'),
               { update: {} });
out.after_stranger_add = allowed();

// Re-adding a group already present must not duplicate it.
await onMember(member({ id: -4004, type: 'supergroup' }, { id: 42 }, 'member'),
               { update: {} });
out.after_duplicate_add = allowed();

await onMember(member({ id: -4004, type: 'supergroup' }, { id: 42 }, 'kicked'),
               { update: {} });
out.after_kick = allowed();

await onMember(member({ id: -4004, type: 'supergroup' }, { id: 42 }, 'administrator'),
               { update: {} });
out.after_readd = allowed();

// Unconditional removal: a group in the table but left by the bot goes away,
// with no owner check on the way out.
await onMember(member(GROUP, { id: 900 }, 'left'), { update: {} });
out.after_unconditional_leave = allowed();

// The bot is already in -2002 without a seeded entry (added before this
// deploy), so no my_chat_member event fires: the owner's mention enrolls it.
const before = queued();
const ownerMsg = message({ id: -2002, type: 'supergroup' },
                         { id: 42, username: 'owner' }, 'hey @bridge_bot');
await onMessage(ownerMsg, { update: { update_id: 107, message: ownerMsg } });
out.after_owner_mention = allowed();
out.owner_mention_queued = queued() - before;

const beforeStranger = queued();
const strangerMsg = message({ id: -3003, type: 'supergroup' },
                            { id: 900, username: 'stranger' }, '@bridge_bot hi');
await onMessage(strangerMsg, { update: { update_id: 108, message: strangerMsg } });
out.after_stranger_mention = allowed();
out.stranger_mention_queued = queued() - beforeStranger;

console.log(JSON.stringify(out));
'''


def _run_harness():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the auto-enroll tests")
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
        (d / "harness.mjs").write_text(AUTO_ENROLL_HARNESS)
        proc = subprocess.run(
            [node, "--experimental-loader", str(loader), str(d / "harness.mjs"),
             str(ROOT / "tgcloud" / "handlers" / "my_chat_member.js"),
             str(ROOT / "tgcloud" / "handlers" / "message.js")],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"auto-enroll harness failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class AutoEnrollTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = _run_harness()


    def test_seeded_row_round_trips(self):
        self.assertEqual(self.out["seeded"], [-1001])

    def test_owner_add_enrolls_the_group(self):
        self.assertEqual(self.out["after_owner_add"], [-1001, -4004])

    def test_non_owner_add_is_ignored(self):
        self.assertEqual(self.out["after_stranger_add"], [-1001, -4004])

    def test_duplicate_add_does_not_duplicate(self):
        self.assertEqual(self.out["after_duplicate_add"], [-1001, -4004])

    def test_kick_removes_the_group(self):
        self.assertEqual(self.out["after_kick"], [-1001])

    def test_readd_after_kick_reenrolls(self):
        self.assertEqual(self.out["after_readd"], [-1001, -4004])

    def test_leave_removes_regardless_of_who_leaves(self):
        self.assertEqual(self.out["after_unconditional_leave"], [-4004])

    def test_owner_mention_enrolls_unseeded_group_and_queues(self):
        self.assertIn(-2002, self.out["after_owner_mention"])
        self.assertEqual(self.out["owner_mention_queued"], 1)

    def test_stranger_mention_does_not_enroll_or_queue(self):
        self.assertNotIn(-3003, self.out["after_stranger_mention"])
        self.assertEqual(self.out["stranger_mention_queued"], 0)


if __name__ == "__main__":
    unittest.main()
