"""Record a public Douyin profile from a Linux VM."""

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import re
import subprocess
import time
from zoneinfo import ZoneInfo

from streamget.platforms.douyin.live_stream import DouyinLiveStream
from recording_urls import recording_input_url


PROFILE = "https://www.douyin.com/user/MS4wLjABAAAA-rbmyegsV8oCoTz-MHRRgBEEpsKpIjeHc55inZZthv5w45pW0lMJsGMhhYG4DcUa"
BERLIN = ZoneInfo("Europe/Berlin")


async def resolve(profile):
    source, _, _ = await resolve_live_source(profile)
    return source


async def resolve_live_source(profile):
    client = DouyinLiveStream(cookies=None, stream_orientation=1)
    room = await client.fetch_app_stream_data(profile)
    stream = await client.fetch_stream_url(room, "SD")
    if not stream.is_live:
        return None, None, None
    room_id = str(room.get("id_str") or room.get("id") or "")
    return recording_input_url(stream)[0], room.get("live_url"), room_id if re.fullmatch(r"\d{7,24}", room_id) else None


def record(url, output, seconds, ffmpeg):
    partial = output.with_suffix(".partial.mkv")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-rw_timeout", "15000000", "-i", url, "-t", str(seconds),
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(partial),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=seconds + 30)
    except subprocess.TimeoutExpired:
        raise RuntimeError("FFmpeg timed out") from None
    if not partial.is_file() or partial.stat().st_size == 0:
        raise RuntimeError("FFmpeg produced no recording")
    check = subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(partial),
        "-map", "0:v:0", "-t", "2", "-f", "null", "-",
    ], capture_output=True, timeout=20)
    if check.returncode:
        raise RuntimeError("Recorded segment could not be decoded")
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
    if args.test_seconds is None and not 14 <= now.hour < 16:
        return
    seconds_left = (now.replace(hour=16, minute=0, second=0, microsecond=0) - now).total_seconds()
    deadline = time.monotonic() + (args.test_seconds + 30 if args.test_seconds else seconds_left)
    if args.drive:
        subprocess.run([
            "rclone", "move", str(args.output_dir), args.drive,
            "--filter", "- *.partial.mkv", "--filter", "+ *.mkv", "--filter", "- **",
        ], check=True)
    while time.monotonic() < deadline:
        try:
            url = asyncio.run(asyncio.wait_for(resolve(args.profile), 22))
            remaining = int(deadline - time.monotonic())
            if url and remaining > 0:
                timestamp = datetime.now(BERLIN).strftime("%Y-%m-%d_%H-%M-%S")
                output = args.output_dir / f"{timestamp}_Douyin_SD.mkv"
                record(url, output, min(args.test_seconds or remaining, remaining), args.ffmpeg)
                print(f"Saved {output} ({output.stat().st_size:,} bytes)", flush=True)
                if args.drive:
                    subprocess.run(["rclone", "moveto", str(output), f"{args.drive.rstrip('/')}/{output.name}"], check=True)
                if args.test_seconds:
                    return
                continue
        except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
            print(f"Recording attempt failed: {type(error).__name__}", flush=True)
            if args.test_seconds:
                raise SystemExit(1) from None
        time.sleep(max(0, min(45, deadline - time.monotonic())))
    if args.test_seconds:
        raise SystemExit("No live recording was available during the test")


if __name__ == "__main__":
    main()
