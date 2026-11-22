"""Relay Douyin to private YouTube broadcasts during the daily Berlin window."""

import asyncio
from datetime import datetime, time as local_time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Event, Thread
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
import httplib2

from cloud_relay import encode
from linux_record import PROFILE, resolve_live_source


BERLIN = ZoneInfo("Europe/Berlin")
WINDOW_START = local_time(13, 45)
WINDOW_END = local_time(16, 30)
LIVE_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def youtube_client(account=None):
    if account is None:
        account = json.loads(os.environ.pop("YOUTUBE_DAILY_OAUTH"))
    credentials = Credentials.from_authorized_user_info(account, scopes=[LIVE_SCOPE])
    client = build("youtube", "v3", http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=20)),
                   cache_discovery=False)
    channels = client.channels().list(part="id", mine=True).execute()["items"]
    if account["channel_id"] not in {item["id"] for item in channels}:
        raise RuntimeError("Unexpected YouTube channel")
    return client


def claim_window(day):
    directory = Path(os.environ.get("YOUTUBE_DAILY_STATE_DIR", "/var/lib/douyin-daily")) / "runs"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        (directory / f"{day}.txt").touch(exist_ok=False, mode=0o600)
    except FileExistsError:
        return False
    return True


def create_broadcast(client, title, stop_at, *, visibility='private', description=""):
    if visibility not in {'private', 'unlisted'}:
        raise ValueError('Unexpected broadcast visibility')
    stream = client.liveStreams().insert(part="snippet,cdn,contentDetails", body={
        "snippet": {"title": title},
        "cdn": {"ingestionType": "rtmp", "frameRate": "variable", "resolution": "variable"},
        "contentDetails": {"isReusable": False},
    }).execute()
    info = stream["cdn"]["ingestionInfo"]
    address = info["rtmpsIngestionAddress"].rstrip("/")
    parsed = urlsplit(address)
    key = info["streamName"]
    if (parsed.scheme != "rtmps" or not parsed.hostname
            or not parsed.hostname.endswith(".youtube.com") or parsed.username
            or parsed.query or parsed.fragment or not re.fullmatch(r"[A-Za-z0-9_-]+", key)):
        raise RuntimeError("Invalid YouTube ingest destination")
    broadcast = client.liveBroadcasts().insert(part="snippet,status,contentDetails", body={
        "snippet": {
            "title": title,
            "description": description,
            "scheduledStartTime": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(timespec="seconds"),
            "scheduledEndTime": stop_at.isoformat(timespec="seconds"),
        },
        "status": {"privacyStatus": visibility},
        "contentDetails": {"enableAutoStart": True, "enableAutoStop": True},
    }).execute()
    bound = client.liveBroadcasts().bind(
        part="status,contentDetails", id=broadcast["id"], streamId=stream["id"],
    ).execute()
    details = bound.get("contentDetails", {})
    if (bound.get("status", {}).get("privacyStatus") != visibility
            or details.get("boundStreamId") != stream["id"]
            or not details.get("enableAutoStart") or not details.get("enableAutoStop")):
        raise RuntimeError("Broadcast visibility and binding were not confirmed")
    print(f"{visibility.title()} YouTube broadcast created: https://www.youtube.com/watch?v={broadcast['id']}", flush=True)
    return f"{address}/{key}", broadcast["id"]


def forward_chat(room, room_id, broadcast_id, stop, account, *, visibility="private"):
    try:
        from chat_forward import run_forwarder
        run_forwarder(room, broadcast_id, visibility=visibility, stop=stop, room_id=room_id,
                      client=youtube_client(account), wait_for_live=True)
    except Exception as error:
        print(f"DAILY_CHAT_FAILED {type(error).__name__}", flush=True)


def pause_until_retry(deadline):
    time.sleep(max(0, min(30, deadline - time.monotonic())))


def main():
    if sys.argv[1:] == ["--verify"]:
        youtube_client()
        print("Verified YouTube authorization for the intended channel.", flush=True)
        return
    now = datetime.now(BERLIN)
    if not WINDOW_START <= now.time() < WINDOW_END:
        print(f"Outside the {WINDOW_START:%H:%M}–{WINDOW_END:%H:%M} Europe/Berlin recording window.", flush=True)
        return
    stop_at = datetime.combine(now.date(), WINDOW_END, BERLIN)
    deadline = time.monotonic() + (stop_at - now).total_seconds()
    account = json.loads(os.environ.pop("YOUTUBE_DAILY_OAUTH"))
    client = youtube_client(account)
    if not claim_window(now.date().isoformat()):
        print("Today's recording window was already claimed.", flush=True)
        return
    part = 0
    while deadline - time.monotonic() > 45:
        try:
            source, room_url, room_id = asyncio.run(asyncio.wait_for(resolve_live_source(PROFILE), 25))
        except Exception as error:
            print(f"Douyin lookup failed: {type(error).__name__}", flush=True)
            pause_until_retry(deadline)
            continue
        if not source or deadline - time.monotonic() <= 45:
            pause_until_retry(deadline)
            continue
        part += 1
        title = f"Douyin live relay — {now.date().isoformat()}"
        if part > 1:
            title += f" (part {part})"
        room = re.fullmatch(r"https://live\.douyin\.com/(\d{7,16})/?", room_url or "")
        description = (f"Original Douyin livestream and chat: {room_url}"
                       if room else f"Original Douyin profile: {PROFILE}")
        destination, broadcast_id = create_broadcast(client, title, stop_at, description=description)
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            break
        stop = Event()
        chat = None
        if room or room_id:
            chat = Thread(target=forward_chat, args=(room[1] if room else room_id, room_id, broadcast_id, stop, account),
                          daemon=True)
            chat.start()
        try:
            result = encode(source, destination, seconds=remaining, timeout=remaining)
            print(f"Encoder exited with code {result.returncode}.", flush=True)
        except subprocess.TimeoutExpired:
            print("Recording window closed.", flush=True)
        finally:
            stop.set()
            if chat:
                chat.join(timeout=5)
        pause_until_retry(deadline)
    if part == 0:
        print("Douyin did not go live during the recording window.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Scheduled YouTube relay failed: {type(error).__name__}.") from None
