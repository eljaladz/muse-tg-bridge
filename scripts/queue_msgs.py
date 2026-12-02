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


def sender_is_bot(msg):
    """Whether the sender is a bot account."""
    return bool((msg.get("from") or {}).get("is_bot"))


def sender_role(msg, owner_id, trusted):
    """Which rule admits a message: `owner`, `trusted_bot`, `bot_relay`, `guest`.

    One decision point, so the poller's authority fields cannot disagree
    with each other. `owner_id` and `trusted` are the resolved values;
    `None` means unresolved, and an unresolved rule admits nobody — the
    owner id is never guessed, and the allowlist vouches for bots only.
    """
    sid = sender_id(msg)
    if owner_id is not None and sid == owner_id:
        return "owner"
    if not sender_is_bot(msg):
        return "guest"
    if trusted is not None and sid in trusted:
        return "trusted_bot"
    return "bot_relay"


def role_is_trusted(role):
    """Whether a role carries owner-equivalent authority."""
    return role in ("owner", "trusted_bot")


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
