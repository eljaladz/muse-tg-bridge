#!/usr/bin/env python3
"""Manage the `trusted_sender_ids` allowlist in the Serverless `config` table.

This script touches ONE key: `trusted_sender_ids`. It never reads or writes
`owner_chat_id`, `bot_username`, or `allowed_group_ids`, so adding or removing
a trusted sender cannot disturb the owner id, the bot username, or the group
allowlist the way a full `seed.py` run would.

The change is applied by a one-off `run` module that is sent inside the request
and never deployed: it reads the current value, parses it defensively (anything
malformed counts as an empty list), applies the change, and upserts the key.
Only numbers are printed — the token, the app id, and every other config value
stay out of the output.

Usage:
  export TGCLOUD_TOKEN='app<id>:<secret>' TGCLOUD_APP_ID='app<id>'
  python3 scripts/trusted.py list             # audit the allowlist
  python3 scripts/trusted.py add 123456789    # grant operator parity
  python3 scripts/trusted.py remove 123456789 # revoke it

Granting a sender owner-equivalent authority is a deliberate act; see
"Operator parity" in docs/cron-task.md before adding one.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402

KEY = "trusted_sender_ids"

# Sent as `sources["endpoints/trusted"]`; never deployed. The SQL is written
# inline so the module has no import beyond the sdk.
TRUSTED_MODULE = """import db from 'sdk/db';
export default async function (args, ctx) {
  const op = (args && args.op) || 'list';
  const key = 'trusted_sender_ids';
  const row = await db.get('SELECT value FROM config WHERE "key" = :k', { ':k': key });
  let ids = [];
  if (row && row.value) {
    try {
      const parsed = JSON.parse(row.value);
      if (Array.isArray(parsed)) ids = parsed.map(Number).filter(Number.isFinite);
    } catch (e) {
      ids = [];
    }
  }
  if (op === 'list') return { ok: true, count: ids.length, ids };
  const id = Number(args.id);
  const present = ids.includes(id);
  let next = ids;
  let changed = false;
  if (op === 'add' && !present) {
    next = ids.concat([id]);
    changed = true;
  } else if (op === 'remove' && present) {
    next = ids.filter((x) => x !== id);
    changed = true;
  }
  if (changed) {
    await db.run(
      'INSERT INTO config ("key", value, updated_at) VALUES (:k, :v, :t) ' +
      'ON CONFLICT("key") DO UPDATE SET value = :v, updated_at = :t',
      { ':k': key, ':v': JSON.stringify(next), ':t': Math.floor(Date.now() / 1000) },
    );
  }
  return { ok: true, op, changed, count: next.length };
}
"""


def _unwrap(result):
    """Peel the /run envelopes to the module's return value."""
    payload = result
    while isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    return payload


def _sender_id(raw):
    """A positive integer sender id, or exit 2 with a clear message."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        print(f"sender id must be a positive integer, got {raw!r}",
              file=sys.stderr)
        sys.exit(2)
    return value


def main():
    parser = argparse.ArgumentParser(
        description="Manage only the trusted_sender_ids config key.")
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("list", help="print the allowlist")
    for name in ("add", "remove"):
        p = sub.add_parser(name, help=f"{name} a sender id")
        p.add_argument("sender_id")
    args = parser.parse_args()

    payload = {"op": args.op}
    if args.op in ("add", "remove"):
        payload["id"] = _sender_id(args.sender_id)

    try:
        app_id = tg_api._app_id(None)
        sources = tg_api.scan_modules()
        sources["endpoints/trusted"] = TRUSTED_MODULE
        result = _unwrap(tg_api.call(app_id, "POST", "/run", {
            "module": "endpoints/trusted",
            "sources": sources,
            "args": payload,
            "ctx": {},
        }))
    except Exception as e:  # noqa: BLE001 - one line, never the credential
        print(json.dumps({"ok": False, "error": str(e)[:200]}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
