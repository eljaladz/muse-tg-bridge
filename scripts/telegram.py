#!/usr/bin/env python3
"""Bot API helpers for the muse-tg-bridge poller. Stdlib only.

The bot token comes from the environment (TELEGRAM_BOT_TOKEN), never
from a file or an argument. When it is not set, the token is taken from
Muse's Secure Vault (connection `custom.telegram`) through the
dynamic-credentials surrogate, the same mechanism the old bridge's
send-message.py uses. Every command prints JSON.

Commands:
  telegram.py send <chat_id> <text> [--parse-mode HTML|MarkdownV2]
                                                send a text message; with
                                                --parse-mode, Telegram renders
                                                the supported HTML tags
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
  telegram.py typing-loop <chat_id> [--interval 2]
                                                keep typing alive: send the typing
                                                action every <interval> seconds
                                                until killed (SIGTERM/SIGINT).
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
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
INCOMING = HERE.parent / "files" / "incoming"


def _token():
    """The raw bot token from the environment, or None (use the vault)."""
    return os.environ.get("TELEGRAM_BOT_TOKEN", "") or None


def _surrogate():
    """The vault surrogate for the bot token, raw (never URL-encoded)."""
    for p in ("/opt/muse/skills/custom-connector-setup/bin",
              "/opt/hatch/skills/skill-creator/bin"):
        if os.path.isdir(p):
            sys.path.insert(0, p)
            break
    from dynamic_credentials import (  # noqa: E402
        dynamic_credential_entry, DynamicCredentialError,
    )
    entry = dynamic_credential_entry("custom.telegram")
    placement = entry.get("placement")
    if not (isinstance(placement, dict) and "url_path_segment" in placement):
        raise DynamicCredentialError(
            f"credential is not url_path_segment: {placement!r}")
    surr = str(entry["surrogate"]).strip()
    if not surr.startswith("hsurr:"):
        raise DynamicCredentialError("authd returned a non-surrogate value")
    return surr


def _bot_url(prefix, method):
    """Bot API URL with the token: env token, else vault surrogate."""
    token = _token()
    if token:
        return f"https://api.telegram.org/{prefix}{token}/{method}"
    # Do NOT URL-encode the surrogate: Sentinel needs the raw hsurr: form.
    return f"https://api.telegram.org/{prefix}{_surrogate()}/{method}"


def api(method, payload=None, timeout=30):
    url = _bot_url("bot", method)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Telegram API HTTP {e.code}: {e.read().decode()[:300]}")


def _check(result):
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")
    return result["result"]


def send_message(chat_id, text, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return _check(api("sendMessage", payload))


def edit_message_text(chat_id, message_id, text, parse_mode=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return _check(api("editMessageText", payload))


def send_rich_message(chat_id, rich_message):
    """Send a Telegram Rich Message (sendRichMessage, Bot API 10.2+).

    rich_message is the InputRichMessage object: exactly one of
    blocks, html, or markdown, plus optional media / is_rtl.
    """
    return _check(api("sendRichMessage",
                      {"chat_id": chat_id, "rich_message": rich_message}))


def send_chat_action(chat_id, action="typing"):
    return _check(api("sendChatAction", {"chat_id": chat_id, "action": action}))


def typing_loop(chat_id, interval=2.0):
    """Keep the typing indicator alive until killed.

    Telegram's typing action lasts about 5 seconds, so re-send it every
    <interval> seconds (default 2, the hermes-agent gateway pace: its
    _keep_typing task sends every 2 seconds, guarded by a per-chat
    minimum interval). Stops cleanly on SIGTERM or SIGINT.
    Prints one JSON line on start (pid, chat_id, interval) and one on
    stop, so the caller can track it. Best-effort per pulse: a single
    failed send is logged to stderr and the loop keeps going.
    """
    import signal
    import time

    stop = {"flag": False}

    def _stop(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(json.dumps({"ok": True, "command": "typing-loop",
                      "chat_id": chat_id, "interval": interval,
                      "pid": os.getpid()}), flush=True)
    pulses = 0
    while not stop["flag"]:
        pulses += 1
        try:
            send_chat_action(chat_id)
        except Exception as e:  # noqa: BLE001 - one failed pulse must not kill the loop
            print(f"typing pulse failed: {e}", file=sys.stderr, flush=True)
        # Sleep in small steps so a stop signal ends the loop promptly.
        waited = 0.0
        while waited < interval and not stop["flag"]:
            time.sleep(0.25)
            waited += 0.25
    print(json.dumps({"ok": True, "command": "typing-loop",
                      "chat_id": chat_id, "pulses": pulses,
                      "stopped": True}), flush=True)
    return {"ok": True, "pulses": pulses}


def delete_message(chat_id, message_id):
    return _check(api("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))


def get_file(file_id):
    return _check(api("getFile", {"file_id": file_id}))


def download(file_id, update_id):
    info = get_file(file_id)
    file_path = info["file_path"]
    url = _bot_url("file", file_path)
    INCOMING.mkdir(parents=True, exist_ok=True)
    local = INCOMING / f"{update_id}_{Path(file_path).name}"
    req = urllib.request.Request(url, headers={"User-Agent": "muse-tg-bridge/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(local, "wb") as f:
        f.write(resp.read())
    return {"local_path": str(local), "file_path": file_path,
            "size": local.stat().st_size}


def send_file(chat_id, kind, path, caption=None):
    import mimetypes
    method = "sendPhoto" if kind == "photo" else "sendDocument"
    field = "photo" if kind == "photo" else "document"
    boundary = "----musetgbridge1234"
    data = open(path, "rb").read()
    filename = Path(path).name
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode()
    if caption:
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode()
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="{field}"; '
             f'filename="{filename}"\r\n'
             f"Content-Type: {mime}\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    url = _bot_url("bot", method)
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return _check(json.loads(resp.read().decode()))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Telegram API HTTP {e.code}: {e.read().decode()[:300]}")


def get_updates(offset=None):
    payload = {"timeout": 0}
    if offset is not None:
        payload["offset"] = offset
    return _check(api("getUpdates", payload, timeout=35))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=[
        "send", "edit", "typing", "typing-loop", "delete", "download", "send-file",
        "send-rich", "webhook", "updates"])
    parser.add_argument("rest", nargs="*")
    parser.add_argument("--offset", type=int, default=None)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--parse-mode", choices=["HTML", "MarkdownV2"],
                        default=None)
    args = parser.parse_args()
    r = args.rest

    try:
        if args.command == "send":
            print(json.dumps(send_message(int(r[0]), r[1], args.parse_mode)))
        elif args.command == "edit":
            print(json.dumps(edit_message_text(int(r[0]), int(r[1]), r[2],
                                             args.parse_mode)))
        elif args.command == "send-rich":
            with open(r[1], encoding="utf-8") as f:
                rich = json.load(f)
            print(json.dumps(send_rich_message(int(r[0]), rich)))
        elif args.command == "typing":
            print(json.dumps(send_chat_action(int(r[0]))))
        elif args.command == "typing-loop":
            typing_loop(int(r[0]), interval=args.interval)
        elif args.command == "delete":
            print(json.dumps(delete_message(int(r[0]), int(r[1]))))
        elif args.command == "download":
            print(json.dumps(download(r[0], r[1])))
        elif args.command == "send-file":
            print(json.dumps(send_file(int(r[0]), r[1], r[2],
                                     r[3] if len(r) > 3 else None)))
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
