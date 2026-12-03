#!/usr/bin/env python3
"""Turn filtered queue rows into agent tasks. Stdlib only.

One row per allowed update comes in; coalesced tasks come out. Grouping is
by chat, forum topic, and sender — never across them — so trust, the reply
header, and the reply target can never be inherited from another sender or
leak into another thread. Kept apart from `queue.py` so that file stays
about dispatching work rather than about assembling it.
"""
import json
import sys

import telegram  # noqa: E402
from queue_msgs import (  # noqa: E402
    HISTORY_TURNS,
    chat_id_of as _chat_id_of,
    media_kind as _media_kind,
    message_of as _message_of,
    msg_date as _msg_date,
    reply_header as _reply_header,
    role_is_trusted as _role_is_trusted,
    sender_id as _sender_id,
    sender_is_bot as _sender_is_bot,
    sender_role as _sender_role,
)
import transcript  # noqa: E402


def discard_bubble(chat_id, message_id):
    """Best-effort delete of an extra arrival bubble for a coalesced task."""
    if not message_id:
        return
    try:
        telegram.delete_message(chat_id, message_id)
    except Exception as e:  # noqa: BLE001 - cleanup is best-effort
        print(json.dumps({"error": "bubble delete failed",
                          "message_id": message_id, "detail": str(e)[:200]}),
              file=sys.stderr)


def _joins(msg, last_msg):
    """Whether msg continues the open task whose last row was last_msg.

    A forum topic is a separate conversation: rows from different topics
    never share a task, or the reply would land in the wrong one.
    """
    # One task is one sender: trust and `reply_header` come from the
    # opening body, so mixing senders would mislabel both. A forum topic
    # is likewise its own conversation; rows from different topics never
    # share a task, or the reply would land in the wrong one.
    if (msg.get("message_thread_id") != last_msg.get("message_thread_id")
            or _sender_id(msg) != _sender_id(last_msg)):
        return False
    group = msg.get("media_group_id")
    if group is not None and group == last_msg.get("media_group_id"):
        return True
    return bool(last_msg.get("text") and _media_kind(msg)
                and not msg.get("caption")
                and 0 <= _msg_date(msg) - _msg_date(last_msg) <= 30)


def coalesce(rows, owner_id=None, trusted=None):
    """Group allowed rows into tasks; rows are already command-free.

    `owner_id` and `trusted` are the resolved values; each task carries
    the sender's id, whether it is a bot, and the single role that admits
    it (`queue_msgs.sender_role`), so the runbook never has to guess
    authority from a bare id. Unresolved values admit nobody.

    A row a routed command produced (`_standalone`) is always its own
    task, so `/image` intent can never be merged onto a neighbouring
    message.
    """
    tasks = []
    current = None
    last_msg = None
    for row in rows:
        body = row["body"]
        msg = _message_of(body)
        chat_id = _chat_id_of(body)
        if (current is not None and not row.get("_standalone")
                and not current.get("_standalone")
                and chat_id == current["chat_id"]
                and _joins(msg, last_msg)):
            current["update_ids"].append(row["update_id"])
            current["bodies"].append(body)
            placeholder = row.get("placeholder_message_id")
            if current["placeholder_message_id"] is None:
                current["placeholder_message_id"] = placeholder
            elif placeholder and placeholder != current["placeholder_message_id"]:
                # one task answers once; sibling arrival bubbles would
                # otherwise sit at "Queued" forever
                discard_bubble(chat_id, placeholder)
        else:
            sender = msg.get("from") or {}
            sender_id = sender.get("id")
            role = _sender_role(msg, owner_id, trusted)
            current = {
                "chat_id": chat_id,
                "update_ids": [row["update_id"]],
                "bodies": [body],
                "placeholder_message_id": row.get("placeholder_message_id"),
                "thread_id": msg.get("message_thread_id"),
                "reply_to_id": msg.get("message_id"),
                "reply_header": _reply_header(msg),
                "sender_id": sender_id if sender_id is not None else None,
                "sender_is_bot": _sender_is_bot(msg),
                "sender_role": role,
                "sender_trusted": _role_is_trusted(role),
                "intent": row.get("intent"),
                # read before the new turns are recorded: the context as it
                # stood when the update arrived, for this topic alone
                "history": transcript.get_history(
                    chat_id, HISTORY_TURNS, msg.get("message_thread_id")),
            }
            current["_standalone"] = row.get("_standalone")
            tasks.append(current)
        last_msg = msg
    for task in tasks:
        task.pop("_standalone", None)
    return tasks
