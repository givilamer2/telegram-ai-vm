#!/usr/bin/env python3
"""Queue a Telegram reminder when the YouTube token nears its 7-day expiry."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import uuid

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))

from authorize_youtube import authorization_url, load_current

TOKEN = BASE_DIR / "youtube-oauth.json"
STATE = Path("/var/lib/codex-telegram")
INBOX = STATE / "schedule-inbox"
MAX_AGE_SECONDS = 5 * 24 * 60 * 60


def main():
    age = None
    if TOKEN.is_file():
        age = time.time() - TOKEN.stat().st_mtime
        if age < MAX_AGE_SECONDS:
            print(f"Token is fresh ({age / 86400:.1f} days old); no reminder.")
            return

    info, source = load_current()
    url = authorization_url(info["client_id"])
    text = (
        "YouTube recorder token is about to expire (Testing mode, 7-day limit).\n\n"
        "Open this URL, sign in with the channel account, approve, then send the code to this bot:\n"
        + url + "\n\n"
        "The VM will install the code automatically. This is the only manual step; "
        "Google requires it because the OAuth app is in Testing mode."
    )
    INBOX.mkdir(parents=True, exist_ok=True)
    state_stat = STATE.stat()
    try:
        os.chown(INBOX, state_stat.st_uid, state_stat.st_gid)
        os.chmod(INBOX, 0o750)
    except OSError:
        pass
    schedule = {
        "id": str(uuid.uuid4()),
        "kind": "reminder",
        "nextAt": int(time.time() * 1000) + 30_000,
        "intervalMs": 0,
        "text": text,
    }
    path = INBOX / (schedule["id"] + ".json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(schedule) + "\n", encoding="utf-8")
    temporary.replace(path)
    label = "missing" if age is None else f"{age / 86400:.1f} days old"
    print(f"Queued renewal reminder {path} ({label}, source={source}).")


if __name__ == "__main__":
    main()
