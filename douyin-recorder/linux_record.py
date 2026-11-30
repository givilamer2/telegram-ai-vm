"""Record a public Douyin profile from a Linux VM."""

import argparse
import asyncio
from datetime import datetime, time as local_time
from pathlib import Path
import re
import subprocess
import time
from zoneinfo import ZoneInfo

from streamget.platforms.douyin.live_stream import DouyinLiveStream
from recording_urls import ffmpeg_live_input_options, recording_input_url


PROFILE = "https://www.douyin.com/user/MS4wLjABAAAA-rbmyegsV8oCoTz-MHRRgBEEpsKpIjeHc55inZZthv5w45pW0lMJsGMhhYG4DcUa"
BERLIN = ZoneInfo("Europe/Berlin")
CHECK_START = local_time(13, 30)
CHECK_INTERVAL = 10

# streamget maps quality names onto the pull-url map by position:
# ORIGIN, FULL_HD1, HD1, SD1, SD2. "OD" is the original (best) pull.
# Try the highest first and fall back only when a URL cannot be resolved.
QUALITY_PREFERENCE = ("OD", "UHD", "HD", "SD")


async def resolve(profile):
    source, _, _ = await resolve_live_source(profile)
    return source


async def resolve_live_source(profile):
    client = DouyinLiveStream(cookies=None, stream_orientation=1)
    room = await client.fetch_app_stream_data(profile)
    if room.get("status") != 2:
        return None, None, None

    room_id = str(room.get("id_str") or room.get("id") or "")
    room_id = room_id if re.fullmatch(r"\d{7,24}", room_id) else None
    live_url = room.get("live_url")

    for quality in QUALITY_PREFERENCE:
        try:
            stream = await client.fetch_stream_url(room, quality)
        except Exception as error:
            print(f"Douyin {quality} URL lookup failed: {type(error).__name__}", flush=True)
            continue
        if not stream.is_live:
            continue
        url, _kind = recording_input_url(stream)
        if not url:
            continue
        print(f"Douyin stream resolved at {stream.quality or quality}.", flush=True)
        return url, live_url, room_id
    return None, None, None


def record(url, output, ffmpeg, seconds=None):
    """Record until the live stream ends. There is deliberately no wall-clock cap
    unless ``seconds`` is supplied for an explicit test run."""
    partial = output.with_suffix(".partial.mkv")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        *ffmpeg_live_input_options(url),
        "-i", url,
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
    ]
    if seconds:
        command.extend(["-t", str(seconds)])
    command.append(str(partial))
    result = subprocess.run(command, capture_output=True)
    if not partial.is_file() or partial.stat().st_size == 0:
        raise RuntimeError("FFmpeg produced no recording")
    check = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(partial),
        "-map", "0:v:0", "-t", "2", "-f", "null", "-",
    ], capture_output=True, timeout=20)
    if check.returncode:
        print("Warning: recorded segment has an undecodable tail; keeping it anyway.", flush=True)
    partial.rename(output)
    if result.returncode:
        print("Stream ended early. Saved the playable part.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default=PROFILE)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--test-seconds", type=int, choices=range(5, 61))
    parser.add_argument("--drive", help="An already configured rclone destination")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(BERLIN)
    if args.test_seconds is None and now.time() < CHECK_START:
        print(f"Waiting until {CHECK_START:%H:%M} Europe/Berlin before checking for the live.", flush=True)
        return

    test_deadline = time.monotonic() + args.test_seconds + 30 if args.test_seconds else None
    if args.drive:
        subprocess.run([
            "rclone", "move", str(args.output_dir), args.drive,
            "--filter", "- *.partial.mkv", "--filter", "+ *.mkv", "--filter", "- **",
        ], check=True)

    while test_deadline is None or time.monotonic() < test_deadline:
        try:
            url = asyncio.run(asyncio.wait_for(resolve(args.profile), 22))
        except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
            print(f"Douyin lookup failed: {type(error).__name__}", flush=True)
            url = None
        if url:
            timestamp = datetime.now(BERLIN).strftime("%Y-%m-%d_%H-%M-%S")
            output = args.output_dir / f"{timestamp}_Douyin_FullHD.mkv"
            try:
                record(url, output, args.ffmpeg, args.test_seconds)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Recording attempt failed: {type(error).__name__}", flush=True)
            else:
                print(f"Saved {output} ({output.stat().st_size:,} bytes)", flush=True)
                if args.drive:
                    subprocess.run(["rclone", "moveto", str(output), f"{args.drive.rstrip('/')}/{output.name}"], check=True)
                if args.test_seconds:
                    return
        if args.test_seconds and test_deadline is not None and time.monotonic() >= test_deadline:
            break
        time.sleep(CHECK_INTERVAL)
    if args.test_seconds:
        raise SystemExit("No live recording was available during the test")


if __name__ == "__main__":
    main()
