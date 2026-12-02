#!/usr/bin/env python3
"""Register the bot command menu with Telegram. Stdlib only.

The menu Telegram shows (the "/" popup) is derived from `COMMANDS` in
`scripts/queue_msgs.py`, the same registry the poller dispatches on, so the
menu and the code cannot drift. Descriptions are what Telegram renders, so
they must stay within its 60-character limit.

Two scopes are always addressed, because a group menu does not inherit the
private one:

  default          the menu in a private chat
  all_group_chats  the menu in every group

Usage:
  export TELEGRAM_BOT_TOKEN='<bot token>'   # or the Secure Vault surrogate
  python3 scripts/commands.py sync    # register the menu (idempotent)
  python3 scripts/commands.py list    # show what Telegram has
  python3 scripts/commands.py delete  # clear both menus

`sync` is safe to re-run and to run after any registry change. Output is
JSON only; the token and app id are never printed.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import telegram  # noqa: E402
from queue_msgs import command_menu  # noqa: E402

MAX_DESCRIPTION = 60
SCOPES = (
    ("default", {"type": "default"}),
    ("all_group_chats", {"type": "all_group_chats"}),
)


def _commands():
    """The registry as Telegram commands, or exit 2 if a description is
    too long for the API."""
    commands = command_menu()
    for entry in commands:
        if len(entry["description"]) > MAX_DESCRIPTION:
            print(f"/{entry['command']} description is "
                  f"{len(entry['description'])} chars; Telegram allows "
                  f"{MAX_DESCRIPTION}", file=sys.stderr)
            sys.exit(2)
    return commands


def _each(fn, commands=None):
    """Apply a Bot API call to both scopes and collect the results."""
    results = {}
    for name, scope in SCOPES:
        results[name] = fn(scope) if commands is None else fn(commands, scope)
    return results


def main():
    parser = argparse.ArgumentParser(
        description="Register the bot command menu with Telegram.")
    parser.add_argument("op", choices=["sync", "list", "delete"])
    args = parser.parse_args()

    try:
        if args.op == "sync":
            commands = _commands()
            out = {"ok": True, "op": "sync", "commands": commands,
                   "scopes": _each(telegram.set_my_commands, commands)}
        elif args.op == "list":
            out = {"ok": True, "op": "list",
                   "scopes": _each(telegram.get_my_commands)}
        else:
            out = {"ok": True, "op": "delete",
                   "scopes": _each(telegram.delete_my_commands)}
    except Exception as e:  # noqa: BLE001 - one line, never the credential
        print(json.dumps({"ok": False, "error": str(e)[:200]}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
