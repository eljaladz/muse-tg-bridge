#!/usr/bin/env python3
"""Per-chat transcript store for the muse-tg-bridge poller. Stdlib only.

One JSONL file per chat under state/transcripts/<chat_id>.jsonl, capped
at the last MAX_STORED records. The queue read path loads a chat's
history before the new turns are recorded, so each task carries the
context that existed when the update arrived. Blank and corrupt lines
are skipped on read, never raised.

Commands:
  transcript.py append <chat_id> <role> <text> [--media <path> ...]
  transcript.py get <chat_id> [--max-turns N]
  transcript.py clear <chat_id>
"""
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRANSCRIPT_DIR = HERE.parent / "state" / "transcripts"
MAX_STORED = 100


def _path(chat_id, thread_id=None):
    """A chat's transcript file; a forum topic gets its own file.

    Topics are separate conversations, so a topic's history must not mix
    with the room's: `<chat_id>_<thread_id>.jsonl` when the update has a
    `message_thread_id`, `<chat_id>.jsonl` otherwise.
    """
    if thread_id is None:
        return TRANSCRIPT_DIR / f"{chat_id}.jsonl"
    return TRANSCRIPT_DIR / f"{chat_id}_{thread_id}.jsonl"


def _records(path):
    """Valid records in file order; blank and corrupt lines are dropped."""
    if not path.is_file():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _rewrite(path, records):
    """Atomic whole-file write: temp file in the same dir, then replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_turn(chat_id, role, text, media_files=None, ts=None, thread_id=None):
    path = _path(chat_id, thread_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": int(ts if ts is not None else time.time()),
           "role": str(role), "text": str(text),
           "media_files": list(media_files or [])}
    records = _records(path)
    records.append(rec)
    if len(records) > MAX_STORED:
        _rewrite(path, records[-MAX_STORED:])
    else:
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
    return rec


def get_history(chat_id, max_turns=15, thread_id=None):
    if max_turns <= 0:
        return []
    return _records(_path(chat_id, thread_id))[-max_turns:]


def clear_history(chat_id, thread_id=None):
    try:
        _path(chat_id, thread_id).unlink()
    except FileNotFoundError:
        pass
    return True


def main():
    parser = argparse.ArgumentParser(description="Per-chat transcript store.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    append = sub.add_parser("append")
    append.add_argument("chat_id")
    append.add_argument("role")
    append.add_argument("text")
    append.add_argument("--media", action="append", default=[])
    get = sub.add_parser("get")
    get.add_argument("chat_id")
    get.add_argument("--max-turns", type=int, default=15)
    clear = sub.add_parser("clear")
    clear.add_argument("chat_id")
    for p in (append, get, clear):
        p.add_argument("--thread-id", type=int, default=None)
    args = parser.parse_args()
    try:
        if args.cmd == "append":
            print(json.dumps(append_turn(args.chat_id, args.role, args.text,
                                         args.media, thread_id=args.thread_id)))
        elif args.cmd == "get":
            print(json.dumps(get_history(args.chat_id, args.max_turns,
                                         args.thread_id)))
        else:
            print(json.dumps({"ok": clear_history(args.chat_id, args.thread_id)}))
    except Exception as e:  # noqa: BLE001 - one JSON error line, exit 1
        print(json.dumps({"ok": False, "error": str(e)[:300]}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
