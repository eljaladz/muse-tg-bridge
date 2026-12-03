import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg_api  # noqa: E402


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
