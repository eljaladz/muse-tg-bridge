#!/usr/bin/env python3
"""The queue tool for the muse-tg-bridge poller. Stdlib only.

Reads pending updates from the Serverless database queue (through
`tgcloud run`, see tgcloud/endpoints/queue.js) and, when that path has
failed three times in a row, switches to plain `getUpdates` polling
until the platform recovers. State lives in state/poll-state.json.

The owner chat and the allowed group ids are deterministic: the
`OWNER_CHAT_ID` environment variable, otherwise the seeded Serverless
settings. They are never guessed from message traffic. A row is
answerable when it comes from the owner or from an allowed group; rows
from any other chat are deleted on sight.

A serverless `read` also claims its rows: they are marked `processing`
for a five-minute lease and are not returned again until the lease
expires or they are released. Slash commands and album coalescing are
handled here, so the agent only ever sees tasks for allowed chats.
Each task carries the forum `thread_id` and the `reply_to_id` to answer
under, the transcript for that topic, and a `reply_header` for bot
senders.

Commands:
  queue.py read            claim and print tasks as JSON
  queue.py ack <id>...     mark updates done (delete rows, or advance the offset)
  queue.py release <id>... put claimed rows back immediately (serverless)
  queue.py count           pending count
  queue.py mode            current mode and state
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402
import telegram  # noqa: E402
import transcript  # noqa: E402
from queue_msgs import (  # noqa: E402
    COMMANDS as _COMMANDS,
    chat_id_of as _chat_id_of,
    command_of as _command_of,
    media_kind as _media_kind,
    message_of as _message_of,
    msg_date as _msg_date,
    reply_header as _reply_header,
    role_is_trusted as _role_is_trusted,
    sender_id as _sender_id,
    sender_is_bot as _sender_is_bot,
    sender_role as _sender_role,
    status_lines as _status_lines,
    unknown_command as _unknown_command,
)

HERE = Path(__file__).resolve().parent
MAX_FAILURES = 3
MAX_REPLIED = 5000
HISTORY_TURNS = 15

DEFAULT_STATE = {"mode": "serverless", "failures": 0, "offset": 0,
                 "owner_chat_id": None, "allowed_group_ids": None,
                 "trusted_sender_ids": None, "replied": [], "flood_until": 0}

# Derived from the registry so help and the Telegram menu cannot drift.
HELP_TEXT = ("Commands:\n"
             + "\n".join(f"/{name} - {desc.lower()}" for name, desc in _COMMANDS)
             + "\nAny other message goes to Muse.")

UNKNOWN_COMMAND_TEXT = ("Unknown command: {token}. Available: "
                        + ", ".join(f"/{name}" for name, _ in _COMMANDS))


def _load_state():
    state = dict(DEFAULT_STATE)
    state.update(tg_api.load_poll_state())
    return state


def _save_state(state):
    return tg_api.update_poll_state(state)



def _scope(owner_id, allowed_group_ids=()):
    """Chats the bot may answer: the owner plus the allowed groups."""
    allowed = set(allowed_group_ids or ())
    if owner_id is not None:
        allowed.add(owner_id)
    return allowed


def _apply_chat_filter(rows, owner_id, allowed_group_ids=()):
    """Keep rows the bot may answer; an unresolved scope keeps nothing."""
    allowed = _scope(owner_id, allowed_group_ids)
    kept, skipped = [], []
    for row in rows:
        (kept if _chat_id_of(row["body"]) in allowed else skipped).append(row)
    return kept, skipped


def _unwrap(result):
    """Peel the /run envelopes to the endpoint's return value.

    The management API wraps the run envelope under "result", and the
    run envelope wraps the endpoint's return value under "result" too,
    so the payload sits two levels down.
    """
    payload = result
    while isinstance(payload, dict) and isinstance(payload.get("result"), dict):
        payload = payload["result"]
    return payload


def _run(app_id, args):
    return _unwrap(tg_api.call(app_id, "POST", "/run", {
        "module": "endpoints/queue",
        "sources": tg_api.scan_modules(),
        "args": args,
        "ctx": {},
    }))


def _serverless_settings(app_id):
    """The seeded runtime settings, or None when the lookup fails."""
    try:
        payload = _run(app_id, {"op": "settings"})
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _settings_loader(app_id):
    """A lazy fetch of the serverless settings payload, called once per run.

    Owner, groups, and trusted senders must come from one snapshot rather
    than three separate reads, and each read re-uploads the module
    sources, so one fetch per run is also three round trips cheaper.
    """
    box = {}

    def load():
        if "payload" not in box:
            box["payload"] = _serverless_settings(app_id)
        return box["payload"]

    return load


def _owner_chat_id(app_id, state, load=None):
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
                _save_state(state)
            return owner
    cached = state.get("owner_chat_id")
    if cached is not None:
        return cached
    if state.get("mode") == "serverless":
        payload = (load or (lambda: _serverless_settings(app_id)))()
        if payload and payload.get("owner_chat_id") is not None:
            try:
                owner = int(payload["owner_chat_id"])
            except (TypeError, ValueError):
                return None
            state["owner_chat_id"] = owner
            _save_state(state)
            return owner
    return None


def _resolve_ids(app_id, state, state_key, payload_key, load=None):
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
    payload = (load or (lambda: _serverless_settings(app_id)))()
    raw = payload.get(payload_key) if payload else None
    if raw is not None:
        try:
            values = [int(i) for i in raw]
        except (TypeError, ValueError):
            values = None
        if values is not None:
            state[state_key] = values
            _save_state(state)
            return values
    return known


def _allowed_group_ids(app_id, state, load=None):
    """Group chats the bot answers in; None when the scope is unknown."""
    return _resolve_ids(app_id, state, "allowed_group_ids",
                        "allowed_group_ids", load)


def _trusted_sender_ids(app_id, state, load=None):
    """Senders with owner-equivalent authority; None when unknown."""
    return _resolve_ids(app_id, state, "trusted_sender_ids",
                        "trusted_sender_ids", load)


def _ack(state, app_id, ids, defer_getupdates=False):
    """Internal non-printing ack; cmd_ack and command handling share it.

    Serverless deletes the rows. In getupdates mode an ack advances the
    offset, unless defer_getupdates is set: a command ack must not move
    the offset past still-unprocessed lower ids, so the caller advances
    it only once the rest of the batch is settled.
    """
    ids = [int(i) for i in ids]
    if state["mode"] == "serverless":
        payload = _run(app_id, {"op": "ack", "ids": ids})
    elif defer_getupdates:
        payload = {"ok": True, "op": "ack", "deferred": True}
    else:
        state["offset"] = max(ids) + 1
        payload = {"ok": True, "op": "ack", "offset": state["offset"]}
    replied = list(state.get("replied", []))
    replied.extend(ids)
    state["replied"] = replied[-MAX_REPLIED:]
    _save_state(state)
    return payload


def _dedup_replied(state, app_id, rows):
    """Delete rows already answered in an earlier run; keep the rest."""
    seen = set(state.get("replied", []))
    fresh, dups = [], []
    for row in rows:
        (dups if row["update_id"] in seen else fresh).append(row)
    if dups:
        _ack(state, app_id, [r["update_id"] for r in dups])
    return fresh, dups




def _coalesce(rows, owner_id=None, trusted=None):
    """Group allowed rows into tasks; rows are already command-free.

    `owner_id` and `trusted` are the resolved values; each task carries
    the sender's id, whether it is a bot, and the single role that admits
    it (`queue_msgs.sender_role`), so the runbook never has to guess
    authority from a bare id. Unresolved values admit nobody.
    """
    tasks = []
    current = None
    last_msg = None
    for row in rows:
        body = row["body"]
        msg = _message_of(body)
        chat_id = _chat_id_of(body)
        if (current is not None and chat_id == current["chat_id"]
                and _joins(msg, last_msg)):
            current["update_ids"].append(row["update_id"])
            current["bodies"].append(body)
            placeholder = row.get("placeholder_message_id")
            if current["placeholder_message_id"] is None:
                current["placeholder_message_id"] = placeholder
            elif placeholder and placeholder != current["placeholder_message_id"]:
                # one task answers once; sibling arrival bubbles would
                # otherwise sit at "Queued" forever
                _discard_bubble(chat_id, placeholder)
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
                # read before the new turns are recorded: the context as it
                # stood when the update arrived, for this topic alone
                "history": transcript.get_history(
                    chat_id, HISTORY_TURNS, msg.get("message_thread_id")),
            }
            tasks.append(current)
        last_msg = msg
    return tasks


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


def _status_text(state, app_id, chat_id, thread_id=None):
    """Queue health for `/status`.

    `oldest_age` is the number of seconds since the oldest live row;
    `none` on an empty queue, and `unknown` when the deploy is too old to
    report timestamps at all (see queue_msgs.status_lines)."""
    if state["mode"] == "serverless":
        payload = _run(app_id, {"op": "count"})
        queued = payload.get("rows")
        abandoned = payload.get("abandoned")
        if "oldest_created_at" in payload:
            oldest = payload.get("oldest_created_at")
            age = "none" if oldest is None else max(0, int(time.time() - oldest))
        else:
            age = None  # older deploy: the field is absent, not zero rows
    else:
        # getUpdates carries no row timestamps: the count is knowable, the
        # age is not. Nothing is ever abandoned here — there is no lease —
        # so 0 is truthful rather than unknown.
        queued = len(telegram.get_updates(offset=state.get("offset") or None))
        abandoned = 0
        age = None
    flood = tg_api.check_flood_cooldown()
    flood_line = (f"flood: cooling {round(flood['remaining'])}s"
                  if flood.get("cooling") else "flood: clear")
    entries = len(transcript.get_history(chat_id, 1000, thread_id))

    return _status_lines(state["mode"], queued, abandoned, age,
                         flood_line, entries)


def _discard_bubble(chat_id, message_id):
    """Best-effort delete of an extra arrival bubble for a coalesced task."""
    if not message_id:
        return
    try:
        telegram.delete_message(chat_id, message_id)
    except Exception as e:  # noqa: BLE001 - cleanup is best-effort
        print(json.dumps({"error": "bubble delete failed",
                          "message_id": message_id, "detail": str(e)[:200]}),
              file=sys.stderr)


def _reply_in_bubble(row, chat_id, text, thread_id=None):
    """Answer a command in its arrival bubble; send fresh if that fails."""
    message_id = row.get("placeholder_message_id")
    if message_id:
        try:
            telegram.edit_message_text(chat_id, message_id, text)
            return
        except Exception:
            pass
    telegram.send_message(chat_id, text, thread_id=thread_id)


def _run_command(state, app_id, chat_id, cmd, row, thread_id=None):
    if cmd in ("new", "reset"):
        transcript.clear_history(chat_id, thread_id)
        _reply_in_bubble(row, chat_id, "Session reset. Context cleared.", thread_id)
    elif cmd == "status":
        _reply_in_bubble(row, chat_id,
                         _status_text(state, app_id, chat_id, thread_id), thread_id)
    else:  # help
        _reply_in_bubble(row, chat_id, HELP_TEXT, thread_id)


def _handle_commands(state, app_id, rows, allowed_chats):
    """Run slash commands; return (remaining rows, acked command count).

    A single-token command that is not in the registry gets one plain
    reply and is acked too, so a typo costs no model turn and cannot be
    mistaken for a prompt. Multi-token slash text is left alone: it is a
    message, not a command.
    """
    remaining, handled = [], 0
    for row in rows:
        body = row["body"]
        chat_id = _chat_id_of(body)
        msg = _message_of(body)
        text = msg.get("text")
        thread_id = msg.get("message_thread_id")
        if chat_id in allowed_chats:
            cmd, unknown = _command_of(text), _unknown_command(text)
        else:
            cmd, unknown = None, None
        if cmd is None and unknown is None:
            remaining.append(row)
            continue
        try:
            if cmd is None:
                _reply_in_bubble(row, chat_id,
                                 UNKNOWN_COMMAND_TEXT.format(token=unknown),
                                 thread_id)
            else:
                _run_command(state, app_id, chat_id, cmd, row, thread_id)
            _ack(state, app_id, [row["update_id"]],
                 defer_getupdates=(state["mode"] != "serverless"))
            handled += 1
        except Exception:
            # leave it unacked: the lease reclaims it, or the offset stays
            remaining.append(row)
    return remaining, handled


def _serverless_read(state, app_id):
    rows = []
    for r in _run(app_id, {"op": "read"}).get("rows", []):
        # placeholder_message_id is the arrival bubble the handler sent:
        # edit it in place into a step log or the reply (see
        # docs/cron-task.md). NULL when the bubble send failed or for
        # callback presses; reply fresh then.
        rows.append({"update_id": r["update_id"], "body": json.loads(r["body"]),
                     "placeholder_message_id": r.get("placeholder_message_id")})
    load = _settings_loader(app_id)
    owner_id = _owner_chat_id(app_id, state, load)
    groups = _allowed_group_ids(app_id, state, load)
    allowed_chats = _scope(owner_id, groups)
    kept, skipped = _apply_chat_filter(rows, owner_id, groups)
    # Rejected rows must not stay claimed: they would be re-read and
    # re-skipped every lease period, and the lowest ids would permanently
    # fill the read window. Delete them only when the scope actually
    # resolved — a transient settings failure must not wipe the queue.
    if owner_id is not None and groups is not None and skipped:
        _ack(state, app_id, [r["update_id"] for r in skipped])
    fresh, _dups = _dedup_replied(state, app_id, kept)
    remaining, handled = _handle_commands(state, app_id, fresh, allowed_chats)
    tasks = _coalesce(remaining, owner_id,
                      _trusted_sender_ids(app_id, state, load))
    state["failures"] = 0
    _save_state(state)
    return {"ok": True, "mode": "serverless", "rows": tasks,
            "skipped": len(skipped), "handled": handled,
            "max_update_id": max((r["update_id"] for r in rows), default=None)}


def _getupdates_read(state):
    updates = telegram.get_updates(offset=state.get("offset") or None)
    rows = [{"update_id": u["update_id"], "body": u,
             "placeholder_message_id": None} for u in updates]
    load = _settings_loader(None)
    owner_id = _owner_chat_id(None, state, load)
    allowed_chats = _scope(owner_id, _allowed_group_ids(None, state, load))
    kept, skipped = _apply_chat_filter(rows, owner_id, allowed_chats)
    remaining, handled = _handle_commands(state, None, kept, allowed_chats)
    tasks = _coalesce(remaining, owner_id,
                      _trusted_sender_ids(None, state, load))
    # An offset confirms everything at or below it, so it can only move
    # once no task is left for the agent: with work pending, the agent's
    # own ack moves it past the whole batch. A handled command may thus
    # re-run if the agent dies mid-run; that is idempotent and safe.
    if rows and not tasks:
        state["offset"] = max(r["update_id"] for r in rows) + 1
    _save_state(state)
    return {"ok": True, "mode": "getupdates", "rows": tasks,
            "skipped": len(skipped), "handled": handled,
            "max_update_id": max((r["update_id"] for r in rows), default=None)}


def _serverless_probe(app_id):
    try:
        _run(app_id, {"op": "count"})
        return True
    except Exception:
        return False


def cmd_read(app_id):
    state = _load_state()
    if state["mode"] == "serverless":
        try:
            print(json.dumps(_serverless_read(state, app_id)))
            return
        except Exception as e:  # noqa: BLE001 - fall through to fallback logic
            state["failures"] = state.get("failures", 0) + 1
            if state["failures"] < MAX_FAILURES:
                _save_state(state)
                print(json.dumps({"ok": False, "mode": "serverless",
                                  "error": str(e)[:300],
                                  "failures": state["failures"]}))
                return
            # Three strikes: switch to getUpdates (webhook must go first,
            # because polling and a webhook are mutually exclusive).
            try:
                telegram.api("deleteWebhook", {"drop_pending_updates": False})
            except Exception as we:  # noqa: BLE001
                print(json.dumps({"ok": False, "mode": "serverless",
                                  "error": f"fallback switch failed: {we}"[:300],
                                  "failures": state["failures"]}))
                return
            state["mode"] = "getupdates"
            state["failures"] = 0
            _save_state(state)
            print(json.dumps(_getupdates_read(state)))
            return
    # getupdates mode: probe the platform first; recover if it is back.
    if _serverless_probe(app_id):
        try:
            tg_api.call(app_id, "POST", "/webhook/sync", {})
        except Exception:
            pass  # webhook sync is best-effort; the queue read still works
        state["mode"] = "serverless"
        state["failures"] = 0
        _save_state(state)
        print(json.dumps(_serverless_read(state, app_id)))
        return
    print(json.dumps(_getupdates_read(state)))


def cmd_ack(app_id, ids):
    print(json.dumps(_ack(_load_state(), app_id, ids)))


def cmd_release(app_id, ids):
    state = _load_state()
    if state["mode"] == "serverless":
        print(json.dumps(_run(app_id, {"op": "release",
                                       "ids": [int(i) for i in ids]})))
    else:
        # getupdates mode has no lease: the offset is the only ack, so
        # nothing was released and nothing can be abandoned here.
        print(json.dumps({"ok": True, "op": "release", "released": 0,
                          "abandoned": 0}))


def cmd_count(app_id):
    state = _load_state()
    if state["mode"] == "serverless":
        print(json.dumps(_run(app_id, {"op": "count"})))
    else:
        updates = telegram.get_updates(offset=state.get("offset") or None)
        print(json.dumps({"ok": True, "mode": "getupdates",
                          "rows": len(updates), "abandoned": 0,
                          "oldest_created_at": None}))


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in (
            "read", "ack", "release", "count", "mode"):
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    app_id = tg_api._app_id(None)
    cmd = sys.argv[1]
    try:
        if cmd == "read":
            cmd_read(app_id)
        elif cmd == "ack":
            if len(sys.argv) < 3:
                print("ack needs at least one update id", file=sys.stderr)
                sys.exit(2)
            cmd_ack(app_id, sys.argv[2:])
        elif cmd == "release":
            if len(sys.argv) < 3:
                print("release needs at least one update id", file=sys.stderr)
                sys.exit(2)
            cmd_release(app_id, sys.argv[2:])
        elif cmd == "count":
            cmd_count(app_id)
        elif cmd == "mode":
            print(json.dumps(_load_state()))
    except Exception as e:  # noqa: BLE001 - report as JSON, keep the cron simple
        print(json.dumps({"ok": False, "error": str(e)[:300]}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
