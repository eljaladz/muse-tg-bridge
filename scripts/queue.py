#!/usr/bin/env python3
"""The queue tool for the muse-tg-bridge poller. Stdlib only.

Reads pending updates from the Serverless database queue (through
`tgcloud run`, see tgcloud/endpoints/queue.js) and, when that path has
failed three times in a row, switches to plain `getUpdates` polling
until the platform recovers. State lives in state/poll-state.json.

The owner chat is locked on first sight: the first chat id ever seen
becomes the owner, and updates from any other chat are skipped.

Commands:
  queue.py read            print pending updates as JSON
  queue.py ack <id>...     mark updates done (delete rows, or advance the offset)
  queue.py count           pending count
  queue.py mode            current mode and state
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402
import telegram  # noqa: E402

HERE = Path(__file__).resolve().parent
STATE_PATH = HERE.parent / "state" / "poll-state.json"
MAX_FAILURES = 3
MAX_REPLIED = 5000


def _load_state():
    if STATE_PATH.is_file():
        return json.loads(STATE_PATH.read_text())
    return {"mode": "serverless", "failures": 0, "offset": 0,
            "owner_chat_id": None, "replied": []}


def _save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")


def _chat_id_of(update):
    msg = update.get("message") or {}
    if msg.get("chat", {}).get("id"):
        return msg["chat"]["id"]
    query = update.get("callback_query") or {}
    if query.get("message", {}).get("chat", {}).get("id"):
        return query["message"]["chat"]["id"]
    if query.get("from", {}).get("id"):
        return query["from"]["id"]
    return None


def _apply_owner_lock(state, rows):
    """Keep only rows from the owner chat; lock the owner on first sight."""
    kept, skipped = [], 0
    for row in rows:
        chat_id = _chat_id_of(row["body"])
        if chat_id is None:
            skipped += 1
            continue
        if state["owner_chat_id"] is None:
            state["owner_chat_id"] = chat_id
        if chat_id != state["owner_chat_id"]:
            skipped += 1
            continue
        kept.append(row)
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


def _serverless_read(state, app_id):
    result = tg_api.call(app_id, "POST", "/run", {
        "module": "endpoints/queue",
        "sources": tg_api.scan_modules(),
        "args": {"op": "read"},
        "ctx": {},
    })
    payload = _unwrap(result)
    rows = []
    for r in payload.get("rows", []):
        body = json.loads(r["body"])
        # placeholder_message_id is the status bubble the handler sent
        # on arrival: edit it in place into a step log as work progresses
        # (see docs/cron-task.md). NULL for callback presses and rows
        # queued before the bubble; reply fresh then.
        rows.append({"update_id": r["update_id"], "body": body,
                     "placeholder_message_id": r.get("placeholder_message_id")})
    kept, skipped = _apply_owner_lock(state, rows)
    state["failures"] = 0
    _save_state(state)
    return {"ok": True, "mode": "serverless", "rows": kept, "skipped": skipped,
            "max_update_id": max((r["update_id"] for r in rows), default=None)}


def _getupdates_read(state):
    updates = telegram.get_updates(offset=state.get("offset") or None)
    rows = [{"update_id": u["update_id"], "body": u,
             "placeholder_message_id": None} for u in updates]
    kept, skipped = _apply_owner_lock(state, rows)
    _save_state(state)
    return {"ok": True, "mode": "getupdates", "rows": kept, "skipped": skipped,
            "max_update_id": max((r["update_id"] for r in rows), default=None)}


def _serverless_probe(app_id):
    try:
        tg_api.call(app_id, "POST", "/run", {
            "module": "endpoints/queue",
            "sources": tg_api.scan_modules(),
            "args": {"op": "count"},
            "ctx": {},
        })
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
    state = _load_state()
    ids = [int(i) for i in ids]
    if state["mode"] == "serverless":
        result = tg_api.call(app_id, "POST", "/run", {
            "module": "endpoints/queue",
            "sources": tg_api.scan_modules(),
            "args": {"op": "ack", "ids": ids},
            "ctx": {},
        })
        # /run wraps the endpoint's return value under two "result" keys.
        print(json.dumps(_unwrap(result)))
    else:
        state["offset"] = max(ids) + 1
        _save_state(state)
        print(json.dumps({"ok": True, "op": "ack", "offset": state["offset"]}))
    replied = state.get("replied", [])
    replied.extend(ids)
    state["replied"] = replied[-MAX_REPLIED:]
    _save_state(state)


def cmd_count(app_id):
    state = _load_state()
    if state["mode"] == "serverless":
        result = tg_api.call(app_id, "POST", "/run", {
            "module": "endpoints/queue",
            "sources": tg_api.scan_modules(),
            "args": {"op": "count"},
            "ctx": {},
        })
        # /run wraps the endpoint's return value under two "result" keys.
        print(json.dumps(_unwrap(result)))
    else:
        updates = telegram.get_updates(offset=state.get("offset") or None)
        print(json.dumps({"ok": True, "mode": "getupdates",
                          "rows": len(updates)}))


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("read", "ack", "count", "mode"):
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
        elif cmd == "count":
            cmd_count(app_id)
        elif cmd == "mode":
            print(json.dumps(_load_state()))
    except Exception as e:  # noqa: BLE001 - report as JSON, keep the cron simple
        print(json.dumps({"ok": False, "error": str(e)[:300]}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
