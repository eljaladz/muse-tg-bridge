#!/usr/bin/env python3
"""Seed runtime settings into the Serverless `config` table.

The settings (owner chat id, bot username, optional allowed group ids)
live in the database, never in deployed code. This script writes them
once through a one-off `run` module that is sent in the request and
never deployed. It prints only a row count, never the values.

Usage:
  export TGCLOUD_TOKEN='app<id>:<secret>' TGCLOUD_APP_ID='app<id>'
  python3 scripts/seed.py --owner-chat-id 123456789 --bot-username mybot \
      [--group-ids '[111, 222]']
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402

SEED_MODULE = """import db from 'sdk/db';
export default async function (args, ctx) {
  const settings = (args && args.settings) || {};
  const ts = Math.floor(Date.now() / 1000);
  let rows = 0;
  for (const [key, value] of Object.entries(settings)) {
    await db.run(
      'INSERT INTO config ("key", value, updated_at) VALUES (:k, :v, :t) ' +
      'ON CONFLICT("key") DO UPDATE SET value = :v, updated_at = :t',
      { ':k': key, ':v': String(value), ':t': ts },
    );
    rows += 1;
  }
  return { ok: true, rows };
}
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner-chat-id", required=True)
    parser.add_argument("--bot-username", required=True)
    parser.add_argument("--group-ids", default="[]",
                        help="JSON array of group chat ids, e.g. '[111, 222]'")
    args = parser.parse_args()
    try:
        groups = json.loads(args.group_ids)
        assert isinstance(groups, list)
    except (json.JSONDecodeError, AssertionError):
        print("--group-ids must be a JSON array", file=sys.stderr)
        sys.exit(2)

    settings = {
        "owner_chat_id": args.owner_chat_id,
        "bot_username": args.bot_username,
        "allowed_group_ids": json.dumps(groups),
    }
    app_id = tg_api._app_id(None)
    sources = tg_api.scan_modules()
    sources["endpoints/seed"] = SEED_MODULE
    result = tg_api.call(app_id, "POST", "/run", {
        "module": "endpoints/seed",
        "sources": sources,
        "args": {"settings": settings},
        "ctx": {},
    })
    print(json.dumps(result))


if __name__ == "__main__":
    main()
