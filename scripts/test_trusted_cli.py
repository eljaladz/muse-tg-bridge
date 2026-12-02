#!/usr/bin/env python3
"""Tests for scripts/trusted.py. Stdlib only.

Two layers:
  * the CLI plumbing (`op` routing, validation, output shape, error path) with
    `tg_api.call` mocked, so no request is ever made;
  * the one-off module itself, executed under Node with `node:sqlite` against a
    real `config` table, so the read-modify-write and the "only one key" promise
    are proven rather than assumed.
All ids are obviously fake fixtures.
"""
import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import trusted  # noqa: E402

_spec = importlib.util.spec_from_file_location("trusted_cli", SCRIPTS / "trusted.py")
trusted_cli = importlib.util.module_from_spec(_spec)
sys.modules["trusted_cli"] = trusted_cli
_spec.loader.exec_module(trusted_cli)

FAKE_OWNER = "1"
FAKE_BOT = "fakebot"
FAKE_GROUPS = "[11]"

MODULE_HARNESS = r'''
import { DatabaseSync } from 'node:sqlite';
import { pathToFileURL } from 'node:url';

const db = new DatabaseSync(':memory:');
db.exec('CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL DEFAULT 0)');
const seed = db.prepare('INSERT INTO config (key, value) VALUES (?, ?)');
seed.run('owner_chat_id', process.argv[3]);
seed.run('bot_username', process.argv[4]);
seed.run('allowed_group_ids', process.argv[5]);
if (process.argv[6] !== '__absent__') seed.run('trusted_sender_ids', process.argv[6]);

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
  async get(sql, params) {
    const { sql: s, args } = bind(sql, params);
    return db.prepare(s).get(...args) ?? null;
  },
  async all(sql, params) {
    const { sql: s, args } = bind(sql, params);
    return db.prepare(s).all(...args);
  },
};

const { default: module_ } = await import(pathToFileURL(process.argv[2]).href);
const args = process.argv[7] === '__none__' ? {} : JSON.parse(process.argv[7]);
const out = { result: await module_(args, {}) };
out.config = {};
for (const row of db.prepare('SELECT key, value FROM config').all()) {
  out.config[row.key] = row.value;
}
console.log(JSON.stringify(out));
'''


def _run_module(stored, args):
    """Execute the one-off module against a real SQLite config table."""
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required for the module tests")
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
        (d / "harness.mjs").write_text(MODULE_HARNESS)
        (d / "trusted_module.mjs").write_text(trusted_cli.TRUSTED_MODULE)
        proc = subprocess.run(
            [node, "--experimental-loader", str(loader), str(d / "harness.mjs"),
             str(d / "trusted_module.mjs"), FAKE_OWNER, FAKE_BOT, FAKE_GROUPS,
             stored, json.dumps(args)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"module harness failed:\n{proc.stderr[-2000:]}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


class ModuleTests(unittest.TestCase):
    """The read-modify-write, run for real against SQLite."""

    def test_list_on_absent_key_is_zero(self):
        out = _run_module("__absent__", {"op": "list"})
        self.assertEqual(out["result"], {"ok": True, "count": 0, "ids": []})

    def test_list_treats_malformed_value_as_empty(self):
        out = _run_module("not json at all", {"op": "list"})
        self.assertEqual(out["result"]["count"], 0)

    def test_list_returns_stored_ids(self):
        out = _run_module("[333,444]", {"op": "list"})
        self.assertEqual(out["result"]["ids"], [333, 444])

    def test_add_to_empty_list_writes_it(self):
        out = _run_module("[]", {"op": "add", "id": 333})
        self.assertEqual(out["result"],
                         {"ok": True, "op": "add", "changed": True, "count": 1})
        self.assertEqual(json.loads(out["config"]["trusted_sender_ids"]), [333])

    def test_add_present_id_changes_nothing(self):
        out = _run_module("[333]", {"op": "add", "id": 333})
        self.assertFalse(out["result"]["changed"])
        self.assertEqual(json.loads(out["config"]["trusted_sender_ids"]), [333])

    def test_remove_drops_exactly_that_id(self):
        out = _run_module("[333,444]", {"op": "remove", "id": 333})
        self.assertEqual(out["result"],
                         {"ok": True, "op": "remove", "changed": True, "count": 1})
        self.assertEqual(json.loads(out["config"]["trusted_sender_ids"]), [444])

    def test_remove_absent_id_changes_nothing(self):
        out = _run_module("[333]", {"op": "remove", "id": 999})
        self.assertFalse(out["result"]["changed"])
        self.assertEqual(json.loads(out["config"]["trusted_sender_ids"]), [333])

    def test_other_keys_are_never_touched(self):
        for op, args in (("list", {"op": "list"}),
                         ("add", {"op": "add", "id": 333}),
                         ("remove", {"op": "remove", "id": 333})):
            out = _run_module("[333]", args)
            self.assertEqual(out["config"]["owner_chat_id"], FAKE_OWNER, op)
            self.assertEqual(out["config"]["bot_username"], FAKE_BOT, op)
            self.assertEqual(out["config"]["allowed_group_ids"], FAKE_GROUPS, op)
            self.assertEqual(sorted(out["config"]), [
                "allowed_group_ids", "bot_username", "owner_chat_id",
                "trusted_sender_ids"], op)

    def test_no_argument_defaults_to_list(self):
        out = _run_module("[333]", {})
        self.assertEqual(out["result"]["ids"], [333])


class CliTests(unittest.TestCase):
    """Routing, validation, and the response/error shape; no network."""

    def _main(self, argv, result=None, side_effect=None):
        out, err = io.StringIO(), io.StringIO()
        call = mock.MagicMock(
            return_value=result if result is not None else {"result": {"ok": True}},
            side_effect=side_effect)
        with mock.patch.object(sys, "argv", ["trusted.py"] + argv), \
                mock.patch.object(trusted_cli.tg_api, "_app_id", return_value="app1"), \
                mock.patch.object(trusted_cli.tg_api, "scan_modules", return_value={}), \
                mock.patch.object(trusted_cli.tg_api, "call", call), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = 0
            try:
                trusted_cli.main()
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue().strip(), err.getvalue().strip(), call

    def test_list_sends_only_the_op(self):
        _, printed, _, call = self._main(["list"])
        body = call.call_args.args[3]
        self.assertEqual(body["args"], {"op": "list"})
        self.assertEqual(body["module"], "endpoints/trusted")
        self.assertEqual(json.loads(printed), {"ok": True})

    def test_add_and_remove_send_the_id(self):
        for op in ("add", "remove"):
            _, _, _, call = self._main([op, "333"])
            self.assertEqual(call.call_args.args[3]["args"], {"op": op, "id": 333})

    def test_payload_carries_only_the_trusted_op(self):
        _, _, _, call = self._main(["add", "333"])
        sources = call.call_args.args[3]["sources"]
        self.assertEqual(list(sources), ["endpoints/trusted"])
        self.assertIn("trusted_sender_ids", sources["endpoints/trusted"])
        for other in ("owner_chat_id", "bot_username", "allowed_group_ids"):
            self.assertNotIn(other, json.dumps(call.call_args.args[3]["args"]))

    def test_result_is_peeled(self):
        nested = {"result": {"result": {"ok": True, "op": "add",
                                        "changed": True, "count": 1}}}
        _, printed, _, _ = self._main(["add", "333"], result=nested)
        self.assertEqual(json.loads(printed),
                         {"ok": True, "op": "add", "changed": True, "count": 1})

    def test_invalid_ids_exit_two_without_calling(self):
        for bad in ("abc", "0", "-5", "1.5"):
            code, printed, err, call = self._main(["add", bad])
            self.assertEqual(code, 2, bad)
            self.assertEqual(printed, "")
            self.assertIn("positive integer", err)
            call.assert_not_called()

    def test_api_failure_exits_one_with_json(self):
        code, printed, err, _ = self._main(
            ["list"], side_effect=RuntimeError("HTTP 401: denied"))
        self.assertEqual(code, 1)
        self.assertEqual(printed, "")
        self.assertEqual(json.loads(err)["ok"], False)
        self.assertIn("401", err)


if __name__ == "__main__":
    unittest.main()
