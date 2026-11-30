import base64
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

def read_json(url, headers):
    with urlopen(Request(url, headers=headers), timeout=25) as response:
        return json.load(response)

try:
    local_oauth = Path(__file__).resolve().with_name('youtube-oauth.json')
    if local_oauth.is_file():
        os.environ['YOUTUBE_DAILY_OAUTH'] = local_oauth.read_text(encoding='utf-8')
        print('DAILY_OAUTH_LOCAL', flush=True)
    else:
        identity = read_json('http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token', {'Metadata-Flavor': 'Google'})
        response = read_json('https://secretmanager.googleapis.com/v1/projects/robust-helix-466315-c6/secrets/douyin-daily-youtube-oauth/versions/latest:access', {'Authorization': 'Bearer ' + identity['access_token']})
        os.environ['YOUTUBE_DAILY_OAUTH'] = base64.b64decode(response['payload']['data']).decode()
        del identity, response
except Exception as error:
    print(f'COMPUTE_FAILED Identity{type(error).__name__}', flush=True)
    raise SystemExit(1) from None

from datetime import datetime
import time
import scheduled_youtube as scheduled
from cloud_relay import encode as transcode
from recording_urls import ffmpeg_live_input_options
import subprocess

def stream_copy(source, destination, timeout=None):
    """Copy the Douyin stream without re-encoding; fall back to x264 on failure.

    No -t cap: the process runs until the live ends. A stream-copy failure is
    retried as a transcode even when it fails immediately, which covers codec
    or ingest rejections as well as mid-stream drops.
    """
    result = subprocess.run([
        'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error',
        *ffmpeg_live_input_options(source), '-i', source,
        '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'flv', destination,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        print('DAILY_COPY_FALLBACK', flush=True)
        return transcode(source, destination)
    return result

scheduled.encode = stream_copy
print('DAILY_READY', flush=True)
now = datetime.now(scheduled.BERLIN)
start = datetime.combine(now.date(), scheduled.WINDOW_START, scheduled.BERLIN)
if now < start:
    print(f'DAILY_WAIT {int((start-now).total_seconds())}s', flush=True)
    time.sleep((start-now).total_seconds())
scheduled.main()
