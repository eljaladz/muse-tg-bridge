#!/usr/bin/env python3
"""Call Telegram's tgcloud management API.

Tokens come from the environment (never from files or arguments):
  TGCLOUD_TOKEN   the CLI access token, form app<id>:<secret>
  TGCLOUD_APP_ID  the public app id, e.g. app1234567

When TGCLOUD_TOKEN is not set, the token is taken from Muse's Secure
Vault (connection `custom.tgcloud`) through the dynamic-credentials
surrogate, the same mechanism the tgcloud connector helper uses. The
app id is public, so it always comes from the environment or --app-id.

The protocol was read from the installed CLI source (@tgcloud/cli 0.2.0).
Deploy sends the full module set as the manifest; modules absent from it
are deleted on the server. Deploy state (last known revision, snapshot)
lives in state/tgcloud-deploy/ next to this script, never in the
project's .tgcloud/ directory, which is CLI machine state.

Usage (reads):
  tg_api.py webhook
  tg_api.py get
  tg_api.py migrate            # pending schema changes
  tg_api.py migrate --dry-run  # preview against the local schema
Usage (writes):
  tg_api.py deploy [--force]
  tg_api.py migrate --apply create_table:config
  tg_api.py run handlers/message --args '{"..."}' --ctx '{"..."}'
  tg_api.py sync [--drop-pending]

Stdlib only.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
STATE_DIR = HERE.parent / "state" / "tgcloud-deploy"
POLL_STATE_PATH = HERE.parent / "state" / "poll-state.json"


# --- shared poller state (queue.py and telegram.py) -------------------------
#
# state/poll-state.json has two writers in separate processes: the poller
# (queue.py) and the outbound helpers (telegram.py, including a background
# typing-loop). Every write re-reads the file and merges, then swaps the
# file in atomically, so a flood write cannot clobber the poller's mode or
# offset and vice versa.

def load_poll_state(path=None):
    p = Path(path) if path else POLL_STATE_PATH
    if p.is_file():
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return {}
    return {}


def update_poll_state(patch, path=None):
    p = Path(path) if path else POLL_STATE_PATH
    state = load_poll_state(p)
    state.update(patch or {})
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return state


def check_flood_cooldown(state=None, now=None):
    """How long outbound Telegram calls must stay quiet."""
    now = time.time() if now is None else now
    state = state if state is not None else load_poll_state()
    until = float(state.get("flood_until") or 0)
    remaining = until - now
    return {"cooling": remaining > 0, "remaining": max(0.0, remaining), "until": until}


def record_flood(retry_after, now=None):
    """Persist a Telegram 429 cooldown so every process sees it."""
    now = time.time() if now is None else now
    return update_poll_state({"flood_until": now + float(retry_after)})


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


class ApiError(RuntimeError):
    pass


CRED = "custom.tgcloud"
HOSTS = ["cloud.telegram.org"]


def _dynamic_credentials():
    """Import the vault-surrogate helper (same one the connector uses)."""
    for p in ("/opt/muse/skills/custom-connector-setup/bin",
              "/opt/hatch/skills/skill-creator/bin"):
        if os.path.isdir(p):
            sys.path.insert(0, p)
            break
    import dynamic_credentials
    return dynamic_credentials


def _token():
    """The raw CLI token from the environment, or None (use the vault)."""
    token = os.environ.get("TGCLOUD_TOKEN", "")
    if token and ":" in token:
        return token
    return None


def _app_id(explicit):
    app_id = explicit or os.environ.get("TGCLOUD_APP_ID", "")
    if not app_id.startswith("app") or not app_id[3:].isdigit():
        raise SystemExit("app id must look like app1234567 "
                         "(--app-id or TGCLOUD_APP_ID)")
    return app_id


def call(app_id, method, path, body=None, token=None):
    token = token or _token()
    url = f"https://cloud.telegram.org/{app_id}/manage{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    else:
        # No raw token: use the Secure Vault surrogate (bearer_header).
        _dynamic_credentials().add_surrogate_to_request(
            req, CRED, allowed_hosts=HOSTS)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise ApiError(f"HTTP {e.code}: {e.read().decode()[:500]}")


# --- local project scan (mirrors the CLI scanner) ---------------------------

def scan_modules(project=PROJECT):
    """Return {module_name: source} for schema.js + tgcloud/{handlers,lib,endpoints}/**/*.js."""
    modules = {}
    root = project / "tgcloud"
    schema = root / "schema.js"
    if schema.is_file():
        modules["schema"] = schema.read_text()
    for dirname, nested in (("handlers", False), ("lib", True), ("endpoints", False)):
        d = root / dirname
        if not d.is_dir():
            continue
        files = sorted(d.rglob("*.js")) if nested else sorted(d.glob("*.js"))
        for f in files:
            rel = f.relative_to(root).as_posix()
            modules[rel[:-3]] = f.read_text()  # strip .js
    return modules


def load_state():
    p = STATE_DIR / "deploy-state.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "deploy-state.json").write_text(json.dumps(state, indent=2) + "\n")


def save_snapshot(canonical_modules):
    snap = STATE_DIR / "snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    for old in snap.rglob("*"):
        if old.is_file():
            old.unlink()
    for name, content in (canonical_modules or {}).items():
        f = snap / (name + ".js")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)


# --- commands ----------------------------------------------------------------

def cmd_deploy(app_id, force):
    modules = scan_modules()
    if not modules:
        print("no modules found under the project", file=sys.stderr)
        sys.exit(2)
    state = load_state()
    expected = None if force else state.get("last_known_revision")
    if expected is None and not force:
        remote = call(app_id, "GET", "/get")
        count = len(remote.get("canonical_modules") or {})
        if count or remote.get("static"):
            print("bot already has deployed modules; fetch first or use --force",
                  file=sys.stderr)
            sys.exit(2)
        expected = remote.get("revision")
    body = {
        "manifest": sorted(modules.keys()),
        "changed_sources": modules,
        "expected_revision": expected,
    }
    resp = call(app_id, "POST", "/deploy", body)
    print(json.dumps(resp, indent=2))
    if resp.get("canonical_modules") is not None:
        save_snapshot(resp["canonical_modules"])
    if resp.get("revision") is not None:
        state["last_known_revision"] = resp["revision"]
        save_state(state)


def cmd_run(app_id, module, args, ctx, extra_module):
    modules = scan_modules()
    if extra_module:
        path, _, name = extra_module.partition("=")
        if not name:
            name = Path(path).stem
        modules[name] = Path(path).read_text()
    if module not in modules:
        print(f"module {module} not in project sources", file=sys.stderr)
        sys.exit(2)
    body = {"module": module, "sources": modules,
            "args": args or {}, "ctx": ctx or {}}
    print(json.dumps(call(app_id, "POST", "/run", body), indent=2))


def cmd_migrate(app_id, dry_run, apply):
    if apply:
        print(json.dumps(call(app_id, "POST", "/migrate", {"apply": apply}), indent=2))
        return
    if dry_run:
        modules = scan_modules()
        body = {"schema": modules.get("schema", ""), "dry_run": True}
        print(json.dumps(call(app_id, "POST", "/migrate", body), indent=2))
        return
    print(json.dumps(call(app_id, "GET", "/migrate"), indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app-id", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", nargs="*", default=None,
                        help="change ids, e.g. create_table:config")
    parser.add_argument("--args", help="JSON object for run")
    parser.add_argument("--ctx", help="JSON object for run")
    parser.add_argument("--extra-module",
                        help="path[=module-name] of a one-off module to include in run sources")
    parser.add_argument("--drop-pending", action="store_true")
    parser.add_argument("command",
                        choices=["webhook", "get", "deploy", "run", "migrate", "sync"])
    parser.add_argument("module", nargs="?", help="module for run, e.g. handlers/message")
    args = parser.parse_args()
    app_id = _app_id(args.app_id)

    if args.command == "webhook":
        print(json.dumps(call(app_id, "GET", "/webhook"), indent=2))
    elif args.command == "get":
        print(json.dumps(call(app_id, "GET", "/get"), indent=2))
    elif args.command == "deploy":
        cmd_deploy(app_id, args.force)
    elif args.command == "run":
        if not args.module:
            print("run needs a module, e.g. handlers/message", file=sys.stderr)
            sys.exit(2)
        cmd_run(app_id, args.module,
                json.loads(args.args) if args.args else None,
                json.loads(args.ctx) if args.ctx else None,
                args.extra_module)
    elif args.command == "migrate":
        cmd_migrate(app_id, args.dry_run, args.apply)
    elif args.command == "sync":
        body = {"drop_pending_updates": True} if args.drop_pending else {}
        print(json.dumps(call(app_id, "POST", "/webhook/sync", body), indent=2))


if __name__ == "__main__":
    main()
