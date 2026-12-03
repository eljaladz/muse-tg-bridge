#!/usr/bin/env python3
"""State persistence and chat-scope resolution for the poller. Stdlib only.

Owns two things the poller needs before it can decide anything:

* the poll-state file (mode, offset, failures, the cached scope lists), and
* who may be answered — the resolved owner chat and the allowed groups.

Every resolver here caches what it learns and never guesses: an unresolved
value admits nobody. Kept apart from `queue.py` so that file can stay about
dispatching work rather than about configuration.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402
from queue_msgs import chat_id_of as _chat_id_of  # noqa: E402

DEFAULT_STATE = {"mode": "serverless", "failures": 0, "offset": 0,
                 "owner_chat_id": None, "allowed_group_ids": None,
                 "trusted_sender_ids": None, "replied": [], "flood_until": 0}


def load_state():
    state = dict(DEFAULT_STATE)
    state.update(tg_api.load_poll_state())
    return state


def save_state(state):
    return tg_api.update_poll_state(state)


def unwrap(result):
    """Peel the /run envelopes to the endpoint's return value.

    The management API wraps the run envelope under "result", and the
    run envelope wraps the endpoint's return value under "result" too,
    so the payload sits two levels down.
    """
    payload = result
    while isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    return payload


def run(app_id, args):
    """Call one queue-endpoint op through `tgcloud run`."""
    return unwrap(tg_api.call(app_id, "POST", "/run", {
        "module": "endpoints/queue",
        "sources": tg_api.scan_modules(),
        "args": args,
        "ctx": {},
    }))


def serverless_settings(app_id):
    """The seeded runtime settings, or None when the lookup fails."""
    try:
        payload = run(app_id, {"op": "settings"})
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def settings_loader(app_id):
    """A lazy fetch of the serverless settings payload, called once per run.

    Owner, groups, and trusted senders must come from one snapshot rather
    than three separate reads, and each read re-uploads the module
    sources, so one fetch per run is also three round trips cheaper.
    """
    box = {}

    def load():
        if "payload" not in box:
            box["payload"] = serverless_settings(app_id)
        return box["payload"]

    return load


def owner_chat_id(app_id, state, load=None):
    """Resolve the owner chat once and cache it; never guess."""
    env = os.environ.get("OWNER_CHAT_ID", "").strip()
    if env:
        try:
            owner = int(env)
        except ValueError:
            owner = None
        if owner is not None:
            if state.get("owner_chat_id") != owner:
                state["owner_chat_id"] = owner
                save_state(state)
            return owner
    cached = state.get("owner_chat_id")
    if cached is not None:
        return cached
    if state.get("mode") == "serverless":
        payload = (load or (lambda: serverless_settings(app_id)))()
        if payload and payload.get("owner_chat_id") is not None:
            try:
                owner = int(payload["owner_chat_id"])
            except (TypeError, ValueError):
                return None
            state["owner_chat_id"] = owner
            save_state(state)
            return owner
    return None


def resolve_ids(app_id, state, state_key, payload_key, load=None):
    """A numeric id list from serverless settings; None when unknown.

    Re-queried every run, because both lists change while the bot runs
    (groups auto-enroll, see tgcloud/handlers/my_chat_member.js). A
    transient settings failure falls back to the last known list, and only
    with no cached list at all is the value unknown — an unknown scope
    must not be mistaken for an empty one.
    """
    cached = state.get(state_key)
    known = [int(i) for i in cached] if isinstance(cached, list) else None
    if state.get("mode") != "serverless":
        # No settings endpoint on this path (getUpdates talks to Telegram
        # directly), so the last list cached by a serverless run is the only
        # value available. Last-known beats unknown here: an unknown chat
        # scope would skip every group row, and the offset advance at the
        # end of the batch would drop those rows for good.
        return known
    payload = (load or (lambda: serverless_settings(app_id)))()
    raw = payload.get(payload_key) if payload else None
    if raw is not None:
        try:
            values = [int(i) for i in raw]
        except (TypeError, ValueError):
            values = None
        if values is not None:
            state[state_key] = values
            save_state(state)
            return values
    return known


def allowed_group_ids(app_id, state, load=None):
    """Group chats the bot answers in; None when the scope is unknown."""
    return resolve_ids(app_id, state, "allowed_group_ids",
                       "allowed_group_ids", load)


def trusted_sender_ids(app_id, state, load=None):
    """Senders with owner-equivalent authority; None when unknown."""
    return resolve_ids(app_id, state, "trusted_sender_ids",
                       "trusted_sender_ids", load)


def scope(owner_id, allowed_group_ids=()):
    """Chats the bot may answer: the owner plus the allowed groups."""
    allowed = set(allowed_group_ids or ())
    if owner_id is not None:
        allowed.add(owner_id)
    return allowed


def apply_chat_filter(rows, owner_id, allowed_group_ids=()):
    """Keep rows the bot may answer; an unresolved scope keeps nothing."""
    allowed = scope(owner_id, allowed_group_ids)
    kept, skipped = [], []
    for row in rows:
        (kept if _chat_id_of(row["body"]) in allowed else skipped).append(row)
    return kept, skipped
