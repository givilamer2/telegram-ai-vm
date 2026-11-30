#!/bin/sh
# Install the tracked recorder files on the recorder VM and report how the
# recorder is scheduled. Run as root with the bundle directory as $1.
set -u

bundle=${1:-}
if [ -z "$bundle" ] || [ ! -f "$bundle/compute_entry.py" ]; then
  echo "RECORDER_DEPLOY_BAD_BUNDLE ${bundle:-<empty>}"
  exit 1
fi

roots="/home /opt /srv /root /usr/local /app /data /var/opt /var/lib/douyin-daily"
find_recorders() {
  find $roots -maxdepth 7 \
    \( -name node_modules -o -name .cache -o -name .npm -o -name .bun \
       -o -name .venv -o -name venv -o -name site-packages -o -name .git \
       -o -name __pycache__ \) -prune -o \
    -name compute_entry.py -printf '%h\n' 2>/dev/null |
  while IFS= read -r dir; do
    if [ -f "$dir/scheduled_youtube.py" ] && [ -f "$dir/linux_record.py" ]; then
      printf '%s\n' "$dir"
    fi
  done | sort -u
}

matches=$(find_recorders)
if [ -z "$matches" ]; then
  echo "RECORDER_DEPLOY_NOT_FOUND"
  echo "--- compute_entry.py hits ---"
  find $roots -maxdepth 7 \
    \( -name node_modules -o -name .cache -o -name .npm -o -name .bun \
       -o -name .venv -o -name venv -o -name site-packages -o -name .git \
       -o -name __pycache__ \) -prune -o \
    -name compute_entry.py -print 2>/dev/null | head -50
else
  for src in $matches; do
    echo "RECORDER_DEPLOY_TARGET $src"
    for file in compute_entry.py linux_record.py scheduled_youtube.py cloud_relay.py chat_forward.py; do
      cp -f "$bundle/$file" "$src/$file"
    done
    if [ -d "$src/src" ]; then
      cp -f "$bundle/src/recording_urls.py" "$src/src/recording_urls.py"
      cp -f "$bundle/src/security_utils.py" "$src/src/security_utils.py"
    fi
    python3 - "$src" <<'PY'
import pathlib
import sys
src = pathlib.Path(sys.argv[1])
for name in ("compute_entry.py", "linux_record.py", "scheduled_youtube.py",
             "cloud_relay.py", "chat_forward.py", "src/recording_urls.py",
             "src/security_utils.py"):
    path = src / name
    compile(path.read_text(encoding="utf-8"), str(path), "exec")
print("RECORDER_DEPLOY_COMPILED", src)
PY
    grep -q 'WINDOW_START = local_time(13, 30)' "$src/scheduled_youtube.py" \
      && echo "RECORDER_DEPLOY_VERIFIED_START $src"
    grep -q 'QUALITY_PREFERENCE = ("OD"' "$src/linux_record.py" \
      && echo "RECORDER_DEPLOY_VERIFIED_QUALITY $src"
  done
fi

echo "=== systemd timers ==="
systemctl list-timers --all --no-pager 2>&1 | head -60
echo "=== matching units ==="
systemctl list-unit-files --no-pager --plain 2>/dev/null | grep -Ei 'douyin|record|youtube|relay' || true
systemctl list-units --all --no-pager 2>/dev/null | grep -Ei 'douyin|record|youtube|relay' || true
for unit in $(systemctl list-unit-files --no-pager --plain 2>/dev/null | awk '{print $1}' | grep -Ei 'douyin|record|youtube|relay'); do
  echo "--- $unit"
  systemctl show "$unit" -p FragmentPath,ExecStart,ActiveState,SubState 2>/dev/null
  systemctl status "$unit" --no-pager -l 2>&1 | head -20
done
echo "=== cron ==="
ls -la /etc/cron.d /etc/cron.daily 2>&1 | head -30
for user in root givilamer2; do
  echo "--- crontab $user"
  crontab -u "$user" -l 2>&1 || true
done
echo "=== processes ==="
ps -eo pid,lstart,cmd 2>/dev/null | grep -Ei 'compute_entry|scheduled_youtube|linux_record|ffmpeg' | grep -v grep || true
echo "=== state dir ==="
ls -la /var/lib/douyin-daily 2>&1
find /var/lib/douyin-daily -maxdepth 3 -type f -printf '%TY-%Tm-%Td %TH:%TM %s %p\n' 2>/dev/null | sort | tail -30
echo "=== recent recorder logs ==="
journalctl --since '3 days ago' --no-pager 2>/dev/null | grep -Ei 'DAILY_|COMPUTE_|scheduled_youtube|compute_entry|douyin' | tail -100 || true
echo "=== recorder deploy done ==="
echo "=== youtube oauth diagnostic ==="
if [ -x /opt/douyin-migration/.venv/bin/python ]; then
  /opt/douyin-migration/.venv/bin/python - <<'PY'
import base64
import json
import urllib.request

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

PROJECT = "robust-helix-466315-c6"
SECRET = "douyin-daily-youtube-oauth"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def get(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.load(response)


def check(info, label):
    print(label, "KEYS", sorted(info.keys()))
    print(label, "CLIENT_ID_SUFFIX", str(info.get("client_id", ""))[-24:])
    print(label, "CLIENT_SECRET_LEN", len(str(info.get("client_secret", ""))))
    print(label, "REFRESH_TOKEN_LEN", len(str(info.get("refresh_token", ""))))
    credentials = Credentials.from_authorized_user_info(info, scopes=[SCOPE])
    try:
        credentials.refresh(Request())
        print(label, "REFRESH_OK", "token_len=" + str(len(credentials.token or "")),
              "expiry=" + str(credentials.expiry))
    except RefreshError as error:
        print(label, "REFRESH_FAILED", type(error).__name__, str(error)[:500])
    except Exception as error:
        print(label, "REFRESH_ERROR", type(error).__name__, str(error)[:500])


try:
    token = get(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        {"Metadata-Flavor": "Google"},
    )["access_token"]
    base = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/{SECRET}"
    versions = get(base + "/versions", {"Authorization": "Bearer " + token}).get("versions", [])
    for version in versions:
        name = version["name"]
        number = name.rsplit("/", 1)[-1]
        print("OAUTH_VERSION", number, version.get("state"), version.get("createTime"))
        if version.get("state") != "ENABLED":
            continue
        payload = get(name + ":access", {"Authorization": "Bearer " + token})["payload"]["data"]
        info = json.loads(base64.b64decode(payload).decode())
        check(info, "OAUTH_VERSION_" + number)
except Exception as error:
    print("OAUTH_DIAG_ERROR", type(error).__name__, str(error)[:500])
PY
else
  echo "OAUTH_DIAG_NO_VENV"
fi
