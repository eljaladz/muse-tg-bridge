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
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402

HERE = Path(__file__).resolve().parent
INCOMING = HERE.parent / "files" / "incoming"
OUTGOING = HERE.parent / "files" / "outgoing"
MAX_TEXT = 4000
MAX_DOCUMENT = 32768
MAX_CHUNKS = 8
MAX_CAPTION = 1024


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


def _flood_remaining():
    """Seconds left on the 429 flood cooldown (0.0 when clear)."""
    return tg_api.check_flood_cooldown()["remaining"]


def _retry_after(body_text):
    """Retry-After seconds from a 429 body; 30.0 when absent or malformed."""
    try:
        return float(json.loads(body_text)["parameters"]["retry_after"])
    except Exception:  # noqa: BLE001 - any bad body falls back to the default
        return 30.0


def _note_flood(retry_after):
    """Persist the 429 cooldown, then raise the shared rate-limit error."""
    tg_api.record_flood(retry_after)
    raise RuntimeError(
        f"Telegram API rate limited (429); cooling down {retry_after:.0f}s")


def api(method, payload=None, timeout=30):
    remaining = _flood_remaining()
    if remaining > 0:
        raise RuntimeError(f"flood cooldown active: {remaining:.0f}s remaining")
    url = _bot_url("bot", method)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        if e.code == 429:
            _note_flood(_retry_after(body))
        raise RuntimeError(f"Telegram API HTTP {e.code}: {body[:300]}")


def _check(result):
    if not result.get("ok"):
        if result.get("error_code") == 429:
            _note_flood(_retry_after(json.dumps(result)))
        raise RuntimeError(f"Telegram API error: {result}")
    return result["result"]


def _topic(payload, thread_id=None, reply_to_id=None):
    """Attach forum-topic and reply targeting to a Bot API payload."""
    if thread_id:
        payload["message_thread_id"] = int(thread_id)
    if reply_to_id:
        payload["reply_to_message_id"] = int(reply_to_id)
    return payload


def send_message(chat_id, text, parse_mode=None, thread_id=None, reply_to_id=None):
    payload = _topic({"chat_id": chat_id, "text": text}, thread_id, reply_to_id)
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return _check(api("sendMessage", payload))


def edit_message_text(chat_id, message_id, text, parse_mode=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return _check(api("editMessageText", payload))


def send_rich_message(chat_id, rich_message, thread_id=None, reply_to_id=None):
    """Send a Telegram Rich Message (sendRichMessage, Bot API 10.2+).

    rich_message is the InputRichMessage object: exactly one of
    blocks, html, or markdown, plus optional media / is_rtl.
    """
    return _check(api("sendRichMessage", _topic(
        {"chat_id": chat_id, "rich_message": rich_message},
        thread_id, reply_to_id)))


def send_chat_action(chat_id, action="typing", thread_id=None):
    return _check(api("sendChatAction", _topic(
        {"chat_id": chat_id, "action": action}, thread_id)))


def typing_loop(chat_id, interval=2.0, max_duration=120.0, thread_id=None):
    """Keep the typing indicator alive until killed or the TTL expires.

    Telegram's typing action lasts about 5 seconds, so re-send it every
    <interval> seconds (default 2, the hermes-agent gateway pace it
    borrows). Stops cleanly on SIGTERM/SIGINT or once max_duration
    seconds have passed, whichever comes first. Prints one JSON line on
    start (pid, chat_id, interval, max_duration, thread_id) and one on
    stop (pulses, stopped_reason), so the caller can track it. Best-effort
    per pulse: a single failed send — including a flood cooldown — is
    logged to stderr and the loop keeps going. `thread_id` keeps the
    pulses inside a forum topic.
    """
    import signal

    stop = {"flag": False}

    def _stop(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(json.dumps({"ok": True, "command": "typing-loop",
                      "chat_id": chat_id, "interval": interval,
                      "max_duration": max_duration, "thread_id": thread_id,
                      "pid": os.getpid()}), flush=True)
    start = time.monotonic()
    pulses = 0
    reason = "ttl"
    while True:
        if stop["flag"]:
            reason = "signal"
            break
        if time.monotonic() - start >= max_duration:
            break
        pulses += 1
        try:
            send_chat_action(chat_id, thread_id=thread_id)
        except Exception as e:  # noqa: BLE001 - one failed pulse must not kill the loop
            print(f"typing pulse failed: {e}", file=sys.stderr, flush=True)
        # Sleep in small steps so a stop signal or the TTL ends it promptly.
        deadline = time.monotonic() + interval
        while not stop["flag"]:
            now = time.monotonic()
            if now >= deadline or now - start >= max_duration:
                break
            time.sleep(0.25)
    print(json.dumps({"ok": True, "command": "typing-loop",
                      "chat_id": chat_id, "pulses": pulses,
                      "stopped_reason": reason, "stopped": True}), flush=True)
    return {"ok": True, "pulses": pulses, "stopped_reason": reason}


def delete_message(chat_id, message_id):
    return _check(api("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))


def get_file(file_id):
    return _check(api("getFile", {"file_id": file_id}))


def download(file_id, update_id):
    info = get_file(file_id)
    file_path = info["file_path"]
    # File downloads live under /file/bot<token>/<file_path>, unlike the
    # /bot<token>/<method> used by every API call.
    url = _bot_url("file/bot", file_path)
    INCOMING.mkdir(parents=True, exist_ok=True)
    local = INCOMING / f"{update_id}_{Path(file_path).name}"
    req = urllib.request.Request(url, headers={"User-Agent": "muse-tg-bridge/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(local, "wb") as f:
        f.write(resp.read())
    return {"local_path": str(local), "file_path": file_path,
            "size": local.stat().st_size}


def send_file(chat_id, kind, path, caption=None, thread_id=None, reply_to_id=None):
    import mimetypes
    remaining = _flood_remaining()
    if remaining > 0:
        raise RuntimeError(f"flood cooldown active: {remaining:.0f}s remaining")
    if caption:
        caption = caption[:MAX_CAPTION]
    method = "sendPhoto" if kind == "photo" else "sendDocument"
    field = "photo" if kind == "photo" else "document"
    boundary = "----musetgbridge1234"
    with open(path, "rb") as f:
        data = f.read()
    filename = Path(path).name
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode()
    if caption:
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode()
    for name, value in (("message_thread_id", thread_id),
                        ("reply_to_message_id", reply_to_id)):
        if value:
            body += f"--{boundary}\r\n".encode()
            body += (f'Content-Disposition: form-data; name="{name}"'
                     f"\r\n\r\n{int(value)}\r\n").encode()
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
        detail = e.read().decode()
        if e.code == 429:
            _note_flood(_retry_after(detail))
        raise RuntimeError(f"Telegram API HTTP {e.code}: {detail[:300]}")


_SIMPLE_TAGS = ("b", "i", "u", "s", "code", "pre", "blockquote", "a")
_TAG_RE = re.compile(r"<(/?)([a-zA-Z]+)([^>]*)>")


def _tag_name(tag):
    m = _TAG_RE.match(tag)
    return m.group(2).lower() if m else None


def _apply_tag(stack, match):
    """Push an opening tag or pop back to its matching close."""
    if match.group(2).lower() not in _SIMPLE_TAGS:
        return
    if not match.group(1):
        stack.append(match.group(0))
        return
    name = match.group(2).lower()
    for i in range(len(stack) - 1, -1, -1):
        if _tag_name(stack[i]) == name:
            del stack[i:]
            break


def _scan_tags(text, stack):
    """Update the open-tag stack with every simple HTML tag in text."""
    for m in _TAG_RE.finditer(text):
        _apply_tag(stack, m)
    return stack


def _tag_overhead(text):
    """Upper bound on chars needed to close and reopen tags at a split point."""
    stack, widest = [], 0
    for m in _TAG_RE.finditer(text):
        _apply_tag(stack, m)
        open_len = sum(len(t) for t in stack)
        close_len = sum(len(f"</{_tag_name(t)}>") for t in stack)
        widest = max(widest, open_len + close_len)
    return widest


def _hard_split(part, budget):
    """Split one over-long paragraph at whitespace (or exactly) within budget."""
    pieces = []
    while len(part) > budget:
        cut = max(part.rfind(c, 0, budget + 1) for c in " \n\t")
        if cut <= 0:
            cut = budget
        pieces.append(part[:cut])
        part = part[cut:].lstrip()
    if part:
        pieces.append(part)
    return pieces


def _pack(text, budget):
    """Greedily pack paragraphs (hard-splitting long ones) into <= budget chunks."""
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        merged = f"{cur}\n\n{para}" if cur else para
        if len(merged) <= budget:
            cur = merged
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        if len(para) <= budget:
            cur = para
            continue
        pieces = _hard_split(para, budget)
        chunks.extend(pieces[:-1])
        cur = pieces[-1]
    if cur:
        chunks.append(cur)
    return chunks


def chunk_text(text, limit=MAX_TEXT):
    """Split text into <= limit chunks, rebalancing simple HTML tags.

    Paragraphs are packed greedily; an over-long paragraph is hard-split
    at whitespace. Each chunk is suffixed " (i/N)" and is wrapped with the
    tags needed to reopen what the previous chunk left open and close what
    it opened. A blob with no whitespace at all is returned whole so the
    caller can fall back to a document.
    """
    if len(text) <= limit:
        return [text]
    if not any(c.isspace() for c in text):
        return [text]
    overhead = _tag_overhead(text)
    reserve = len(" (00/00)")
    while True:
        budget = limit - reserve - overhead
        if budget < 1:
            return [text]
        chunks = _pack(text, budget)
        need = len(f" ({len(chunks)}/{len(chunks)})")
        if need <= reserve:
            break
        reserve = need
    out, stack, n = [], [], len(chunks)
    for i, body in enumerate(chunks, 1):
        prefix = "".join(stack)
        end = _scan_tags(body, stack)
        close = "".join(f"</{_tag_name(t)}>" for t in reversed(end))
        out.append(f"{prefix}{body}{close} ({i}/{n})")
        stack = end
    return out


_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]*-{3,}[\s:|-]*\|?\s*$", re.M)
_TABLE_HEAD = re.compile(r"^\s*\|.*\|\s*$", re.M)
_TASK_ITEM = re.compile(r"^\s*[-*] \[[ xX]\] ", re.M)
_FENCE = re.compile(r"^\s*```", re.M)


def has_rich_markup(text):
    """Whether text carries Markdown that only a rich message renders.

    A GFM table is the case that matters: as plain `sendMessage` text the
    pipes and the `|---|` rule show up literally, while the rich
    `markdown` variant parses them into a real table. Check lists and
    fenced code blocks are the same story.
    """
    return bool(_TABLE_HEAD.search(text) and _TABLE_RULE.search(text)
                or _TASK_ITEM.search(text)
                or _FENCE.search(text))


def _rich_allowed(parse_mode):
    """Rich markdown is only safe when the text was not written as HTML."""
    return not parse_mode or str(parse_mode).lower().startswith("markdown")


def send_smart(chat_id, text, parse_mode=None, thread_id=None, reply_to_id=None):
    """Deliver text as one message, a rich message, chunks, or a document.

    The ladder: up to 4000 characters is one plain message, unless the
    text carries Markdown that needs the rich parser (a GFM table, a
    check list, a code fence); up to 32768 characters is one rich
    markdown message, which takes the whole range without fragmenting the
    answer into `(1/N)` parts; when Telegram refuses the rich send, or
    the text is longer than that, it falls back to paragraph-aware chunks
    and finally to a `.md` document. `parse_mode="HTML"` text skips the
    rich rung: its tags are not Markdown.

    `thread_id` keeps every part in the same forum topic; `reply_to_id`
    targets the incoming message and is used on the first part only.
    """
    rich_wanted = len(text) > MAX_TEXT or has_rich_markup(text)
    if not rich_wanted:
        return {"ok": True, "method": "message",
                "message": send_message(chat_id, text, parse_mode,
                                        thread_id, reply_to_id)}
    if len(text) <= MAX_DOCUMENT and _rich_allowed(parse_mode):
        # One rich message beats fragmented chunks, and a rejected rich
        # send must not fail the turn: fall through to chunking.
        try:
            result = send_rich_message(chat_id, {"markdown": text},
                                       thread_id, reply_to_id)
            return {"ok": True, "method": "rich_message", "message": result}
        except Exception as e:  # noqa: BLE001 - ladder step, not the end
            print(json.dumps({"error": "rich send failed",
                              "detail": str(e)[:200]}),
                  file=sys.stderr, flush=True)
    chunks = chunk_text(text)
    if (len(text) <= MAX_DOCUMENT and len(chunks) <= MAX_CHUNKS
            and all(len(c) <= MAX_TEXT for c in chunks)):
        messages = [send_message(chat_id, c, parse_mode, thread_id,
                                 reply_to_id if i == 0 else None)
                    for i, c in enumerate(chunks)]
        return {"ok": True, "method": "chunks", "count": len(chunks),
                "messages": messages}
    OUTGOING.mkdir(parents=True, exist_ok=True)
    path = OUTGOING / f"{int(time.time())}_reply.md"
    path.write_text(text, encoding="utf-8")
    result = send_file(chat_id, "document", str(path), text[:MAX_CAPTION],
                       thread_id, reply_to_id)
    return {"ok": True, "method": "document", "path": str(path),
            "message": result}


def get_updates(offset=None):
    payload = {"timeout": 0}
    if offset is not None:
        payload["offset"] = offset
    return _check(api("getUpdates", payload, timeout=35))



def set_my_commands(commands, scope=None):
    """Register the bot command menu. `commands` is a list of
    {command, description}; `scope` narrows where the menu applies."""
    payload = {"commands": commands}
    if scope:
        payload["scope"] = scope
    return _check(api("setMyCommands", payload))


def get_my_commands(scope=None):
    payload = {}
    if scope:
        payload["scope"] = scope
    return _check(api("getMyCommands", payload))


def delete_my_commands(scope=None):
    payload = {}
    if scope:
        payload["scope"] = scope
    return _check(api("deleteMyCommands", payload))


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
