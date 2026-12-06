"""notify.py - text me from Mining Control, using the Personal Assistant's Telnyx number.

Nothing is copied: every send reads the key from C:\\Dev\\personal-assistant\\.env, the sending number and messaging
profile from its data\\telnyx.json, and my phone from its assistant.db (settings.owner_phone, read-only), so the
assistant stays the one place those live. The assistant itself doesn't need to be running.

Every text is also written to the events log. A daily cap (alerts.max_texts_per_day) is enforced in alerts.py.
"""
from __future__ import annotations

import json
import os
import sqlite3
import urllib.request

PA_DIR = r"C:\Dev\personal-assistant"
TELNYX_MESSAGES = "https://api.telnyx.com/v2/messages"


def _env_value(path: str, key: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def load_config(pa_dir: str = PA_DIR) -> dict:
    """{api_key, from, profile, to} from the assistant's files. Raises if anything is missing."""
    key = _env_value(os.path.join(pa_dir, ".env"), "TELNYX_API_KEY")
    with open(os.path.join(pa_dir, "data", "telnyx.json"), "r", encoding="utf-8") as f:
        tx = json.load(f)
    db = os.path.join(pa_dir, "data", "assistant.db").replace("\\", "/")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        row = con.execute("SELECT value FROM settings WHERE key = 'owner_phone'").fetchone()
    finally:
        con.close()
    to = (row[0] if row else "") or ""
    try:                                   # the assistant stores settings JSON-encoded ("\"+1403555...\"")
        decoded = json.loads(to)
        if isinstance(decoded, str):
            to = decoded
    except (TypeError, ValueError):
        pass
    cfg = {"api_key": key, "from": tx.get("phone_number") or "", "profile": tx.get("messaging_profile_id") or "",
           "to": to.strip()}
    missing = [k for k in ("api_key", "from", "to") if not cfg[k]]
    if missing:
        raise RuntimeError("texting not set up: missing " + ", ".join(missing))
    return cfg


def send_text(text: str, pa_dir: str = PA_DIR, opener=urllib.request.urlopen) -> str:
    """Send one SMS to me. Returns the Telnyx message id; raises on failure."""
    cfg = load_config(pa_dir)
    body = {"from": cfg["from"], "to": cfg["to"], "text": text[:600]}
    if cfg["profile"]:
        body["messaging_profile_id"] = cfg["profile"]
    req = urllib.request.Request(TELNYX_MESSAGES, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": "Bearer " + cfg["api_key"],
                                          "Content-Type": "application/json", "Accept": "application/json"})
    with opener(req, timeout=40) as r:   # Windows DNS here can stall 12 s on a cold lookup
        doc = json.loads(r.read().decode("utf-8", "replace"))
    return ((doc or {}).get("data") or {}).get("id") or ""
