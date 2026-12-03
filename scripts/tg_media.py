import json
import urllib.error
import urllib.request
from pathlib import Path

from tg_client import api, _check, _bot_url, _flood_remaining, _note_flood, _retry_after

HERE = Path(__file__).resolve().parent
INCOMING = HERE.parent / "files" / "incoming"
MAX_CAPTION = 1024


def get_file(file_id):
    return _check(api("getFile", {"file_id": file_id}))


def download(file_id, update_id):
    info = get_file(file_id)
    file_path = info["file_path"]
    # File downloads live under /file/bot<token>/<file_path>, unlike the
    # /bot<token>/<method> used by every API call.
    url = _bot_url("file/bot", file_path)
    INCOMING.mkdir(parents=True, exist_ok=True)
    local = INCOMING / f"{update_id}_{Path(file_path).name}"
    req = urllib.request.Request(url, headers={"User-Agent": "muse-tg-bridge/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(local, "wb") as f:
        f.write(resp.read())
    return {"local_path": str(local), "file_path": file_path,
            "size": local.stat().st_size}


def send_file(chat_id, kind, path, caption=None, thread_id=None, reply_to_id=None):
    import mimetypes
    remaining = _flood_remaining()
    if remaining > 0:
        raise RuntimeError(f"flood cooldown active: {remaining:.0f}s remaining")
    if caption:
        caption = caption[:MAX_CAPTION]
    method = "sendPhoto" if kind == "photo" else "sendDocument"
    field = "photo" if kind == "photo" else "document"
    boundary = "----musetgbridge1234"
    with open(path, "rb") as f:
        data = f.read()
    filename = Path(path).name
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode()
    if caption:
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode()
    for name, value in (("message_thread_id", thread_id),
                        ("reply_to_message_id", reply_to_id)):
        if value:
            body += f"--{boundary}\r\n".encode()
            body += (f'Content-Disposition: form-data; name="{name}"'
                     f"\r\n\r\n{int(value)}\r\n").encode()
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="{field}"; '
             f'filename="{filename}"\r\n'
             f"Content-Type: {mime}\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    url = _bot_url("bot", method)
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return _check(json.loads(resp.read().decode()))
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        if e.code == 429:
            _note_flood(_retry_after(detail))
        raise RuntimeError(f"Telegram API HTTP {e.code}: {detail[:300]}")
