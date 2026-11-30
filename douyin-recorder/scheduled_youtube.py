"""Relay Douyin to private YouTube broadcasts from 13:30 Europe/Berlin until the live ends."""

import asyncio
from datetime import datetime, time as local_time, timedelta, timezone
import fcntl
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
WINDOW_START = local_time(13, 30)
CHECK_INTERVAL = 10
CHECK_UNTIL = local_time(23, 59)
# After a recording part ends, wait this many checks (1 minute) for a stream
# restart before treating the live as finished.
OFFLINE_GRACE_CHECKS = 6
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


def acquire_recorder_lock():
    """Take a process-lifetime lock so retries are allowed but duplicates are not.

    Unlike the old date-named claim file, an flock is released automatically if
    the recorder crashes, so a restarted job can resume instead of reporting
    that today's window was already claimed.
    """
    directory = Path(os.environ.get("YOUTUBE_DAILY_STATE_DIR", "/var/lib/douyin-daily"))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "recorder.lock"
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    os.chmod(path, 0o600)
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def create_broadcast(client, title, *, visibility='private', description=""):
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
    # Deliberately no scheduledEndTime: the broadcast runs until ingest ends,
    # with enableAutoStop ending it when the Douyin live finishes.
    broadcast = client.liveBroadcasts().insert(part="snippet,status,contentDetails", body={
        "snippet": {
            "title": title,
            "description": description,
            "scheduledStartTime": (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat(timespec="seconds"),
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


_account = None


def load_account():
    """Read the current OAuth account, preferring a locally re-authorized file.

    The file is written by authorize_youtube.py. Re-reading it on every retry
    lets a running service recover after the user re-authorizes, without a
    restart. The environment copy remains the fallback for the secret flow.
    """
    global _account
    local = Path(__file__).resolve().with_name("youtube-oauth.json")
    if local.is_file():
        _account = json.loads(local.read_text(encoding="utf-8"))
    elif _account is None:
        raw = os.environ.get("YOUTUBE_DAILY_OAUTH")
        if not raw:
            raise RuntimeError("No YouTube OAuth credentials available")
        _account = json.loads(raw)
    return _account


def build_client(wait_seconds=None):
    """Build the authorized client, retrying token-refresh failures.

    If the token is re-authorized later in the day, this process can recover
    without waiting for tomorrow's timer. It stops retrying at 23:00 Berlin so
    it cannot overlap the next daily run.
    """
    if wait_seconds is None:
        now = datetime.now(BERLIN)
        end = now.replace(hour=23, minute=0, second=0, microsecond=0)
        wait_seconds = max(600, (end - now).total_seconds())
    deadline = time.monotonic() + wait_seconds
    delay = CHECK_INTERVAL
    while True:
        try:
            return youtube_client(load_account())
        except Exception as error:
            print(f"YouTube authorization failed: {type(error).__name__}", flush=True)
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 60)


def forward_chat(room, room_id, broadcast_id, stop, account, *, visibility="private"):
    try:
        from chat_forward import run_forwarder
        run_forwarder(room, broadcast_id, visibility=visibility, stop=stop, room_id=room_id,
                      client=youtube_client(account), wait_for_live=True)
    except Exception as error:
        print(f"DAILY_CHAT_FAILED {type(error).__name__}", flush=True)


def wait_until_start():
    now = datetime.now(BERLIN)
    start = datetime.combine(now.date(), WINDOW_START, BERLIN)
    if now < start:
        delay = (start - now).total_seconds()
        print(f"Waiting {int(delay)}s until {WINDOW_START:%H:%M} Europe/Berlin.", flush=True)
        time.sleep(delay)


def main():
    if sys.argv[1:] == ["--verify"]:
        youtube_client()
        print("Verified YouTube authorization for the intended channel.", flush=True)
        return
    wait_until_start()
    account = load_account()
    client = build_client()
    account = load_account()
    lock = acquire_recorder_lock()
    if lock is None:
        print("Another recorder process is already running.", flush=True)
        return
    part = 0
    recorded_any = False
    offline_checks = 0
    try:
        while True:
            if not recorded_any and datetime.now(BERLIN).time() >= CHECK_UNTIL:
                print("No Douyin live by 23:59 Europe/Berlin. Recorder finished.", flush=True)
                break
            try:
                source, room_url, room_id = asyncio.run(asyncio.wait_for(resolve_live_source(PROFILE), 25))
            except Exception as error:
                print(f"Douyin lookup failed: {type(error).__name__}", flush=True)
                time.sleep(CHECK_INTERVAL)
                continue

            if not source:
                if recorded_any:
                    offline_checks += 1
                    if offline_checks >= OFFLINE_GRACE_CHECKS:
                        print("Douyin live ended. Recorder finished.", flush=True)
                        break
                time.sleep(CHECK_INTERVAL)
                continue

            offline_checks = 0
            part += 1
            today = datetime.now(BERLIN).date().isoformat()
            title = f"Douyin live relay — {today}"
            if part > 1:
                title += f" (part {part})"
            room = re.fullmatch(r"https://live\.douyin\.com/(\d{7,16})/?", room_url or "")
            description = (f"Original Douyin livestream and chat: {room_url}"
                           if room else f"Original Douyin profile: {PROFILE}")
            try:
                destination, broadcast_id = create_broadcast(client, title, description=description)
            except Exception as error:
                print(f"Broadcast creation failed: {type(error).__name__}", flush=True)
                time.sleep(CHECK_INTERVAL)
                continue

            stop = Event()
            chat = None
            if room or room_id:
                chat = Thread(
                    target=forward_chat,
                    args=(room[1] if room else room_id, room_id, broadcast_id, stop, account),
                    daemon=True,
                )
                chat.start()
            try:
                result = encode(source, destination)
                print(f"Encoder exited with code {result.returncode}.", flush=True)
            except subprocess.TimeoutExpired:
                print("Encoder timed out.", flush=True)
            except Exception as error:
                print(f"Encoder failed: {type(error).__name__}", flush=True)
            finally:
                stop.set()
                if chat:
                    chat.join(timeout=5)
            recorded_any = True
            time.sleep(CHECK_INTERVAL)
    finally:
        lock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Scheduled YouTube relay failed: {type(error).__name__}.") from None
