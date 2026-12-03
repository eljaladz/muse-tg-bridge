#!/usr/bin/env python3
"""Pure readers and text over a Telegram update/queue row. Stdlib only.

No state, no I/O beyond nothing: these just pick fields out of the raw
update dicts the queue stores and render the messages the poller sends, so
the poller's policy code (`queue.py`) can stay about policy. Imported with
`from queue_msgs import ...`, which keeps the names available for tests and
callers.

This module is also the single source of truth for the slash commands: the
poller's dispatch and help text, and the Telegram menu
(`scripts/commands.py sync`), all read `COMMANDS`.
"""

# How many transcript turns a task carries as context.
HISTORY_TURNS = 15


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


# Descriptions are what Telegram shows, so each must stay within its
# 60-character limit. `ask` and `image` are routing prefixes: they hand the
# remainder to the agent as a task. `/update` is deliberately absent —
# anything that mutates the peer's checkout stays a prompt, so a stray
# mention cannot invoke it through the menu.
COMMANDS = (
    ("new", "Start a fresh session for this chat"),
    ("reset", "Clear this chat's session (same as /new)"),
    ("status", "Show bridge, queue and flood status"),
    ("help", "List the available commands"),
    ("ask", "Ask Muse a question"),
    ("image", "Request an image from Muse"),
)

COMMAND_NAMES = tuple(name for name, _ in COMMANDS)

# Commands that take a remainder and route it to the agent as a task.
ROUTED_COMMANDS = ("ask", "image")

# Derived from the registry so help and the Telegram menu cannot drift.
HELP_TEXT = ("Commands:\n"
             + "\n".join(f"/{name} - {desc.lower()}" for name, desc in COMMANDS)
             + "\nAny other message goes to Muse.")

UNKNOWN_COMMAND_TEXT = ("Unknown command: {token}. Available: "
                        + ", ".join(f"/{name}" for name, _ in COMMANDS))


def command_menu():
    """The registry as Telegram `BotCommand` objects."""
    return [{"command": name, "description": desc} for name, desc in COMMANDS]


def _single_token(text):
    """The lowercased, `@mention`-stripped slash token, else None.

    Only a one-token message qualifies; `/ask@bot do X` is not this.
    """
    if not is_command(text):
        return None
    parts = text.strip().split()
    if len(parts) != 1:
        return None
    return parts[0].lower().split("@", 1)[0]


def command_of(text):
    """The handled command in text, or None. Bare single-token commands only."""
    token = _single_token(text)
    if token is None or token[1:] not in COMMAND_NAMES:
        return None
    return token[1:]


def split_command(text):
    """`(name, rest)` for a registered command, else None.

    A bare command yields an empty `rest`. A command followed by arguments
    is only recognised for the routing commands (`ask`, `image`); for every
    other registered command a remainder is not a command at all, so
    `/status extra` keeps behaving as ordinary message text. The
    `@bot_username` suffix is stripped before matching either way.
    """
    if not is_command(text):
        return None
    parts = text.strip().split(None, 1)
    token = parts[0].lower().split("@", 1)[0]
    name = token[1:]
    if name not in COMMAND_NAMES:
        return None
    rest = parts[1].strip() if len(parts) > 1 else ""
    if rest and name not in ROUTED_COMMANDS:
        return None
    return name, rest


def unknown_command(text):
    """A single-token slash command not in `COMMANDS`, as `/name`.

    Multi-token slash text is left alone: `/ask@bot do X` routes through
    `split_command`, and `/foo bar` is a prompt, not a command.
    """
    token = _single_token(text)
    if token is None or token[1:] in COMMAND_NAMES:
        return None
    return token


def status_lines(mode, queue, abandoned, oldest_age, flood_line, transcript_n):
    """The `/status` report, one `label: value` line each.

    A `None` value means the endpoint could not supply the field (an
    older deploy) and prints `unknown`; a string value is a sentinel such
    as `none` for an empty queue and prints as-is.
    """
    def show(value, suffix=""):
        if value is None:
            return "unknown"
        if isinstance(value, str):
            return value
        return f"{value}{suffix}"

    return "\n".join([
        f"mode: {mode}",
        f"queue: {show(queue)}",
        f"abandoned: {show(abandoned)}",
        f"oldest_age: {show(oldest_age, 's')}",
        flood_line,
        f"transcript: {transcript_n} entries",
    ])
