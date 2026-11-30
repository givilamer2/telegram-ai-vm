"""One-off YouTube relay test for a public Douyin live room."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))

from streamget.platforms.douyin.live_stream import DouyinLiveStream

from cloud_relay import encode
from recording_urls import ffmpeg_live_input_options, recording_input_url
from scheduled_youtube import BERLIN, create_broadcast, load_account, youtube_client

STATE_DIR = Path("/var/lib/douyin-daily")
URL_FILE = STATE_DIR / "test-relay-url.txt"
STATUS_FILE = STATE_DIR / "test-relay-status.txt"


async def resolve_room(url):
    client = DouyinLiveStream(cookies=None, stream_orientation=1)
    room = await client.fetch_web_stream_data(url)
    if room.get("status") != 2:
        raise RuntimeError(f"Room is not live (status={room.get('status')})")
    anchor = room.get("anchor_name") or "Douyin"
    live_url = room.get("live_url") or url
    for quality in ("OD", "UHD", "HD", "SD"):
        try:
            stream = await client.fetch_stream_url(room, quality)
        except Exception:
            continue
        if stream.is_live:
            source, _ = recording_input_url(stream)
            if source:
                return source, anchor, live_url, stream.quality or quality
    raise RuntimeError("No usable stream URL")


def copy_relay(source, destination, seconds):
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        *ffmpeg_live_input_options(source), "-i", source,
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
        "-t", str(seconds), "-f", "flv", destination,
    ]
    result = subprocess.run(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=seconds + 60,
    )
    if result.returncode:
        tail = result.stderr.decode("utf-8", "replace")[-500:]
        print(f"TEST_RELAY_COPY_FAILED {result.returncode} {tail}", flush=True)
        return None
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="https://live.douyin.com/<id>")
    parser.add_argument("--seconds", type=int, default=600)
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    URL_FILE.unlink(missing_ok=True)
    STATUS_FILE.write_text("starting\n", encoding="utf-8")
    started = datetime.now(BERLIN)

    print(f"TEST_RELAY_RESOLVE {args.url}", flush=True)
    source, anchor, live_url, quality = asyncio.run(
        asyncio.wait_for(resolve_room(args.url), 40)
    )
    print(f"TEST_RELAY_SOURCE quality={quality} anchor={anchor} live_url={live_url}", flush=True)

    account = load_account()
    client = youtube_client(account)
    title = f"Douyin test relay — {anchor} — {started:%Y-%m-%d %H:%M}"
    description = f"10-minute test relay of {live_url}"
    destination, broadcast_id = create_broadcast(
        client, title, visibility="unlisted", description=description,
    )
    watch_url = f"https://www.youtube.com/watch?v={broadcast_id}"
    URL_FILE.write_text(watch_url + "\n", encoding="utf-8")
    STATUS_FILE.write_text(f"live {watch_url}\n", encoding="utf-8")
    print(f"TEST_RELAY_URL {watch_url}", flush=True)

    result = copy_relay(source, destination, args.seconds)
    if result is None:
        print("TEST_RELAY_TRANSCODE_FALLBACK", flush=True)
        result = encode(source, destination, seconds=args.seconds, timeout=args.seconds + 60)
    print(f"TEST_RELAY_DONE returncode={result.returncode}", flush=True)

    try:
        client.liveBroadcasts().transition(
            part="status", broadcastStatus="complete", id=broadcast_id,
        ).execute()
        print("TEST_RELAY_COMPLETE", flush=True)
    except Exception as error:
        print(f"TEST_RELAY_COMPLETE_SKIPPED {type(error).__name__}", flush=True)
    STATUS_FILE.write_text(f"done returncode={result.returncode} {watch_url}\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"TEST_RELAY_FAILED {type(error).__name__}: {error}", flush=True)
        raise SystemExit(1) from None
