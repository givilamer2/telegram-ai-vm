"""Cloud Run encoder for a single YouTube broadcast."""

import asyncio
import os
import subprocess

from linux_record import PROFILE, resolve
from recording_urls import ffmpeg_live_input_options


def encode(source, destination, seconds, timeout):
    return subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        *ffmpeg_live_input_options(source), "-i", source, "-t", str(seconds),
        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-r", "30", "-g", "60", "-sc_threshold", "0",
        "-b:v", "2000k", "-maxrate", "2000k", "-bufsize", "4000k",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
        "-f", "flv", destination,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)


def main():
    destination = os.environ.pop("YOUTUBE_INGEST_URL")
    source = asyncio.run(asyncio.wait_for(resolve(PROFILE), 25))
    if not source:
        raise SystemExit("Douyin did not return a live source.")
    print("Douyin source resolved. Starting YouTube encoder.", flush=True)
    result = encode(source, destination, seconds=7200, timeout=7260)
    print(f"YouTube encoder exited with code {result.returncode}.", flush=True)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Cloud encoder failed: {type(error).__name__}.") from None
