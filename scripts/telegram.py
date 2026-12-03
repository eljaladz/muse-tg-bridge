#!/usr/bin/env python3
"""Bot API helpers for the muse-tg-bridge poller. Stdlib only.

The bot token comes from the environment (TELEGRAM_BOT_TOKEN), never
from a file or an argument. When it is not set, the token is taken from
Muse's Secure Vault (connection `custom.telegram`) through the
dynamic-credentials surrogate, the same mechanism the old bridge's
send-message.py uses. Every command prints JSON.

Commands:
  telegram.py send <chat_id> <text> [--parse-mode HTML|MarkdownV2]
                                                send a message, picking the
                                                delivery automatically: one
                                                message up to 4000 chars,
                                                numbered chunks up to 8 parts
                                                and 32768 chars, otherwise a
                                                .md document. --parse-mode
                                                makes Telegram render the
                                                supported HTML tags
                                                (<b>, <i>, <code>, <pre>,
                                                <a href>, <blockquote>,
                                                <tg-spoiler>, ...) or
                                                MarkdownV2. See
                                                docs/rich-messages.md.
  telegram.py edit <chat_id> <message_id> <text> [--parse-mode ...]
                                                edit a message in place
  telegram.py send-rich <chat_id> <json_file>   send a rich message
                                                (sendRichMessage, Bot API 10.2+):
                                                the JSON file holds the
                                                rich_message object — exactly one
                                                of blocks, html, or markdown,
                                                plus optional media / is_rtl.
                                                See docs/rich-messages.md.
  telegram.py typing <chat_id>                  send the typing action
  telegram.py typing-loop <chat_id> [--interval 2] [--max-duration 120]
                                                keep typing alive: send the typing
                                                action every <interval> seconds
                                                until killed (SIGTERM/SIGINT) or
                                                --max-duration elapses, whichever
                                                comes first.
                                                This is the hermes-agent gateway
                                                pattern: a long-lived worker
                                                re-sends sendChatAction while the
                                                agent thinks, because one typing
                                                pulse lasts only ~5 seconds.
                                                Hermes re-sends every 2 seconds;
                                                the default here matches that.
                                                Run it in the background while
                                                working on a reply, kill it
                                                before delivering the reply.
  telegram.py delete <chat_id> <message_id>     delete a message
  telegram.py download <file_id> <update_id>    download a file to files/incoming/
  telegram.py send-file <chat_id> photo|document <path> [caption]
  telegram.py webhook info|delete               webhook state
  telegram.py updates [--offset N]              getUpdates (blind poll)
"""
import argparse
import json
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402

HERE = Path(__file__).resolve().parent

from tg_client import (  # noqa: F401
    api, _bot_url, _check, _flood_remaining, _note_flood, _retry_after,
    _surrogate, _token)
from tg_media import INCOMING, download, get_file, send_file  # noqa: F401
from tg_outbound import (  # noqa: F401
    chunk_text, delete_message, delete_my_commands, edit_message_text,
    get_my_commands, get_updates, has_rich_markup, send_chat_action,
    send_message, send_rich_message, send_smart, set_my_commands,
    typing_loop, _apply_tag, _FENCE, _SIMPLE_TAGS, _TABLE_HEAD, _TABLE_RULE,
    _TAG_RE, _TASK_ITEM, _hard_split, _pack, _rich_allowed, _scan_tags,
    _tag_name, _tag_overhead, _topic, OUTGOING, MAX_TEXT, MAX_DOCUMENT,
    MAX_CHUNKS, MAX_CAPTION)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=[
        "send", "edit", "typing", "typing-loop", "delete", "download", "send-file",
        "send-rich", "webhook", "updates"])
    parser.add_argument("rest", nargs="*")
    parser.add_argument("--offset", type=int, default=None)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--max-duration", type=float, default=120.0)
    parser.add_argument("--thread-id", type=int, default=None)
    parser.add_argument("--reply-to", type=int, default=None)
    parser.add_argument("--parse-mode", choices=["HTML", "MarkdownV2"],
                        default=None)
    args = parser.parse_args()
    r = args.rest

    try:
        if args.command == "send":
            print(json.dumps(send_smart(int(r[0]), r[1], args.parse_mode,
                                        args.thread_id, args.reply_to)))
        elif args.command == "edit":
            print(json.dumps(edit_message_text(int(r[0]), int(r[1]), r[2],
                                             args.parse_mode)))
        elif args.command == "send-rich":
            with open(r[1], encoding="utf-8") as f:
                rich = json.load(f)
            print(json.dumps(send_rich_message(int(r[0]), rich,
                                              args.thread_id, args.reply_to)))
        elif args.command == "typing":
            print(json.dumps(send_chat_action(int(r[0]), thread_id=args.thread_id)))
        elif args.command == "typing-loop":
            typing_loop(int(r[0]), interval=args.interval,
                        max_duration=args.max_duration,
                        thread_id=args.thread_id)
        elif args.command == "delete":
            print(json.dumps(delete_message(int(r[0]), int(r[1]))))
        elif args.command == "download":
            print(json.dumps(download(r[0], r[1])))
        elif args.command == "send-file":
            print(json.dumps(send_file(int(r[0]), r[1], r[2],
                                     r[3] if len(r) > 3 else None,
                                     args.thread_id, args.reply_to)))
        elif args.command == "webhook":
            if r[0] == "info":
                print(json.dumps(_check(api("getWebhookInfo", {}))))
            elif r[0] == "delete":
                print(json.dumps(_check(api("deleteWebhook", {"drop_pending_updates": False}))))
            else:
                parser.error("webhook needs info or delete")
        elif args.command == "updates":
            print(json.dumps(get_updates(args.offset)))
    except (RuntimeError, urllib.error.URLError) as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
