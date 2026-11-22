
import base64
import json
import os
import sys
from urllib.request import Request, urlopen

def read_json(url, headers):
    with urlopen(Request(url, headers=headers), timeout=25) as response:
        return json.load(response)

try:
    identity = read_json('http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token', {'Metadata-Flavor': 'Google'})
    response = read_json('https://secretmanager.googleapis.com/v1/projects/robust-helix-466315-c6/secrets/douyin-daily-youtube-oauth/versions/1:access', {'Authorization': 'Bearer ' + identity['access_token']})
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

def stream_copy(source, destination, seconds, timeout):
    started = time.monotonic()
    result = subprocess.run([
        'ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error',
        *ffmpeg_live_input_options(source), '-i', source, '-t', str(seconds),
        '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'flv', destination,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    remaining = min(seconds, timeout) - int(time.monotonic() - started)
    if result.returncode and remaining > 20:
        print('DAILY_COPY_FALLBACK', flush=True)
        return transcode(source, destination, remaining, remaining)
    return result

authorization = os.environ['YOUTUBE_DAILY_OAUTH']
scheduled.youtube_client()
os.environ['YOUTUBE_DAILY_OAUTH'] = authorization
del authorization
scheduled.encode = stream_copy
print('DAILY_READY', flush=True)
now = datetime.now(scheduled.BERLIN)
start = datetime.combine(now.date(), scheduled.WINDOW_START, scheduled.BERLIN)
if now < start:
    time.sleep((start-now).total_seconds())
scheduled.main()
