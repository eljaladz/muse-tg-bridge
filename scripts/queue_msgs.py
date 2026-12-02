#!/usr/bin/env python3
"""Pure readers over a Telegram update/queue row. Stdlib only.

No state, no I/O: these just pick fields out of the raw update dicts the
queue stores, so the poller's policy code (`queue.py`) can stay about
policy. Imported with `from queue_msgs import ...`, which keeps the names
available for tests and callers.
"""


def chat_id_of(update):
    """The chat a row belongs to, including a callback press."""
    msg = update.get("message") or {}
    if msg.get("chat", {}).get("id"):
        return msg["chat"]["id"]
    query = update.get("callback_query") or {}
    if query.get("message", {}).get("chat", {}).get("id"):
        return query["message"]["chat"]["id"]
    if query.get("from", {}).get("id"):
        return query["from"]["id"]
    return None


def message_of(body):
    """The `message` object of an update, or an empty dict."""
    return body.get("message") or {}


def msg_date(msg):
    """Unix seconds the message was sent, 0 when absent."""
    return int(msg.get("date") or 0)


def media_kind(msg):
    """`photo`, `document`, or None."""
    if msg.get("photo"):
        return "photo"
    if msg.get("document"):
        return "document"
    return None


def sender_id(msg):
    """The numeric `from.id` of a message, or None."""
    return (msg.get("from") or {}).get("id")


def reply_header(msg):
    """`to: @bot` prefix when another bot sent the message, else ''.

    Bot-to-bot protocol: an answer to a bot opens with the recipient so
    the other agent knows the message is addressed to it.
    """
    sender = msg.get("from") or {}
    username = sender.get("username")
    if sender.get("is_bot") and username:
        return f"to: @{username}\n\n"
    return ""


def is_command(text):
    return bool(text) and text.strip().startswith("/")


def command_of(text):
    """The handled command in text, or None. Bare commands only."""
    if not is_command(text):
        return None
    parts = text.strip().split()
    if len(parts) != 1:
        return None
    token = parts[0].lower().split("@", 1)[0]
    if token in ("/new", "/reset", "/status", "/help"):
        return token[1:]
    return None
