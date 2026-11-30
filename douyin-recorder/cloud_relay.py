"""Cloud Run encoder for a YouTube broadcast.

Runs until the Douyin live stream ends; there is no fixed maximum duration.
"""

import asyncio
import os
import subprocess

from linux_record import PROFILE, resolve
from recording_urls import ffmpeg_live_input_options


def encode(source, destination, seconds=None, timeout=None):
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        *ffmpeg_live_input_options(source), "-i", source,
        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", "-r", "30", "-g", "60", "-sc_threshold", "0",
        "-b:v", "6000k", "-maxrate", "6000k", "-bufsize", "12000k",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-max_muxing_queue_size", "4096",
    ]
    if seconds:
        command.extend(["-t", str(seconds)])
    command.extend(["-f", "flv", destination])
    return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)


def main():
    destination = os.environ.pop("YOUTUBE_INGEST_URL")
    source = asyncio.run(asyncio.wait_for(resolve(PROFILE), 25))
    if not source:
        raise SystemExit("Douyin did not return a live source.")
    print("Douyin source resolved. Starting YouTube encoder.", flush=True)
    result = encode(source, destination)
    print(f"YouTube encoder exited with code {result.returncode}.", flush=True)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Cloud encoder failed: {type(error).__name__}.") from None
