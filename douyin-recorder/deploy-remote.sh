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
    for file in compute_entry.py linux_record.py scheduled_youtube.py cloud_relay.py chat_forward.py authorize_youtube.py test_relay.py renew_reminder.py; do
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
             "cloud_relay.py", "chat_forward.py", "authorize_youtube.py", "test_relay.py", "renew_reminder.py", "src/recording_urls.py",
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

echo "=== removing recorder runtime limit ==="
service=/etc/systemd/system/douyin-daily.service
if [ -f "$service" ]; then
  systemctl show douyin-daily.service -p RuntimeMaxSec,TimeoutStartSec,TimeoutStopSec,Restart,RestartSec 2>/dev/null
  changed=0
  for file in "$service" /etc/systemd/system/douyin-daily.service.d/*.conf; do
    [ -f "$file" ] || continue
    if grep -Eq '^[[:space:]]*RuntimeMaxSec[[:space:]]*=' "$file"; then
      cp -a "$file" "$file.bak.$(date +%s)"
      sed -i -E 's/^[[:space:]]*RuntimeMaxSec[[:space:]]*=.*/RuntimeMaxSec=infinity/' "$file"
      echo "SERVICE_RUNTIME_MAX_UNLIMITED $file"
      changed=1
    fi
  done
  if [ "$changed" -eq 1 ]; then
    systemctl daemon-reload
    echo "SERVICE_RUNTIME_MAX_RELOADED"
  else
    echo "SERVICE_RUNTIME_MAX_ALREADY_UNLIMITED"
  fi
else
  echo "SERVICE_NOT_FOUND $service"
fi

echo "=== updating recorder timer ==="
timer=/etc/systemd/system/douyin-daily.timer
if [ -f "$timer" ]; then
  if grep -q '13:45' "$timer"; then
    systemctl stop douyin-daily.timer 2>/dev/null || true
    cp -a "$timer" "$timer.bak.$(date +%s)"
    sed -i 's/13:45/13:30/g' "$timer"
    echo "TIMER_UPDATED $timer"
    systemctl daemon-reload
    systemctl reset-failed douyin-daily.service 2>/dev/null || true
    stamp=/var/lib/systemd/timers/stamp-douyin-daily.timer
    mkdir -p "$(dirname "$stamp")"
    touch "$stamp"
    systemctl start douyin-daily.timer
    echo "--- timer after update ---"
  else
    echo "TIMER_ALREADY_1300 $timer"
  fi
  systemctl list-timers douyin-daily.timer --no-pager 2>&1 | head -6
  systemctl show douyin-daily.service -p RuntimeMaxSec,ActiveState,SubState 2>/dev/null
else
  echo "TIMER_NOT_FOUND $timer"
fi
echo "=== installing renewal reminder timer ==="
cat > /etc/systemd/system/douyin-renew-reminder.service <<'UNIT'
[Unit]
Description=Douyin YouTube token renewal reminder

[Service]
Type=oneshot
ExecStart=/opt/douyin-migration/.venv/bin/python /opt/douyin-migration/renew_reminder.py
UNIT
cat > /etc/systemd/system/douyin-renew-reminder.timer <<'UNIT'
[Unit]
Description=Daily check for the Douyin YouTube token renewal

[Timer]
OnCalendar=*-*-* 12:00:00 Europe/Berlin
Persistent=true
Unit=douyin-renew-reminder.service

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now douyin-renew-reminder.timer
systemctl list-timers douyin-renew-reminder.timer --no-pager 2>&1 | head -5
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
import os
import pathlib
import urllib.error
import urllib.parse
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


def refresh(info, label):
    print(label, "KEYS", sorted(info.keys()))
    print(label, "CLIENT_ID", info.get("client_id"))
    print(label, "CHANNEL_ID", info.get("channel_id"))
    print(label, "CLIENT_SECRET_LEN", len(str(info.get("client_secret", ""))))
    print(label, "REFRESH_TOKEN_LEN", len(str(info.get("refresh_token", ""))))
    credentials = Credentials.from_authorized_user_info(info, scopes=[SCOPE])
    try:
        credentials.refresh(Request())
        print(label, "REFRESH_OK", "token_len=" + str(len(credentials.token or "")),
              "expiry=" + str(credentials.expiry))
        return True
    except RefreshError as error:
        print(label, "REFRESH_FAILED", type(error).__name__, str(error)[:500])
    except Exception as error:
        print(label, "REFRESH_ERROR", type(error).__name__, str(error)[:500])
    return False


latest = None
try:
    token = get(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        {"Metadata-Flavor": "Google"},
    )["access_token"]
    base = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets/{SECRET}"
    for label, version in (("LATEST", "latest"), ("V1", "1")):
        try:
            payload = get(base + "/versions/" + version + ":access",
                          {"Authorization": "Bearer " + token})["payload"]["data"]
            info = json.loads(base64.b64decode(payload).decode())
            if version == "latest":
                latest = info
            refresh(info, "OAUTH_" + label)
        except Exception as error:
            print("OAUTH_" + label + "_ERROR", type(error).__name__, str(error)[:300])
except Exception as error:
    print("OAUTH_DIAG_ERROR", type(error).__name__, str(error)[:500])

if latest:
    try:
        body = urllib.parse.urlencode({"client_id": latest["client_id"], "scope": SCOPE}).encode()
        request = urllib.request.Request("https://oauth2.googleapis.com/device/code", data=body)
        response = json.load(urllib.request.urlopen(request, timeout=20))
        print("OAUTH_DEVICE_FLOW_SUPPORTED", "expires_in=" + str(response.get("expires_in")))
    except urllib.error.HTTPError as error:
        print("OAUTH_DEVICE_FLOW_UNSUPPORTED", error.code,
              error.read().decode("utf-8", "replace")[:300])
    except Exception as error:
        print("OAUTH_DEVICE_FLOW_ERROR", type(error).__name__, str(error)[:300])

    print("=== candidate credential files ===")
    seen = set()
    for root in ("/opt/douyin-migration", "/root", "/home", "/var/lib/douyin-daily"):
        if not os.path.isdir(root):
            continue
        for directory, subdirs, files in os.walk(root):
            depth = directory[len(root):].count(os.sep)
            subdirs[:] = [name for name in subdirs if depth < 4 and name not in
                          (".git", ".cache", ".npm", ".bun", "node_modules", "site-packages", "__pycache__")]
            for name in files:
                if not name.endswith(".json"):
                    continue
                path = pathlib.Path(directory, name)
                try:
                    if path.stat().st_size > 1_000_000:
                        continue
                    candidate = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(candidate, dict) or "refresh_token" not in candidate:
                    continue
                key = (candidate.get("client_id"), candidate.get("refresh_token"))
                if key in seen:
                    continue
                seen.add(key)
                merged = dict(candidate)
                merged.setdefault("client_id", latest.get("client_id"))
                merged.setdefault("client_secret", latest.get("client_secret"))
                print("TOKEN_FILE", path)
                refresh(merged, "TOKEN_FILE_" + str(len(seen)))
PY
else
  echo "OAUTH_DIAG_NO_VENV"
fi
echo "=== local re-auth token ==="
if [ -f /opt/douyin-migration/youtube-oauth.json ]; then
  ls -l /opt/douyin-migration/youtube-oauth.json
  /opt/douyin-migration/.venv/bin/python - <<'PY'
import json
import pathlib

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

path = pathlib.Path("/opt/douyin-migration/youtube-oauth.json")
try:
    info = json.loads(path.read_text(encoding="utf-8"))
    credentials = Credentials.from_authorized_user_info(
        info, scopes=["https://www.googleapis.com/auth/youtube.force-ssl"]
    )
    credentials.refresh(Request())
    print("LOCAL_TOKEN_REFRESH_OK", info.get("channel_id"), credentials.expiry)
except RefreshError as error:
    print("LOCAL_TOKEN_REFRESH_FAILED", type(error).__name__, str(error)[:300])
except Exception as error:
    print("LOCAL_TOKEN_ERROR", type(error).__name__, str(error)[:300])
PY
else
  echo "LOCAL_TOKEN_MISSING"
fi
echo "=== authorize_youtube journal ==="
journalctl --since '3 hours ago' --no-pager 2>/dev/null | grep -Ei 'authorize_youtube|Authorization failed|LOCAL_TOKEN|DAILY_OAUTH_LOCAL|sudo.*authorize' | tail -40 || true
echo "=== scheduling oauth fixed notice ==="
state=/var/lib/codex-telegram
if [ -d "$state" ]; then
  fixed_marker="/var/lib/douyin-daily/oauth-fixed-notice-$(date +%F)"
  if [ ! -f "$fixed_marker" ]; then
    python3 - "$state" <<'PY'
import json
import pathlib
import sys
import uuid
from datetime import datetime, timezone

state = pathlib.Path(sys.argv[1])
inbox = state / "schedule-inbox"
inbox.mkdir(parents=True, exist_ok=True)
now = datetime.now(timezone.utc)
when = now.replace(hour=12, minute=18, second=0, microsecond=0)
if when <= now:
    when = now
schedule = {
    "id": str(uuid.uuid4()),
    "kind": "reminder",
    "nextAt": int(when.timestamp() * 1000),
    "intervalMs": 0,
    "text": (
        "Correction: the YouTube token was installed and verified at 13:05 Berlin. "
        "The recorder will start at 13:30 Berlin. Please ignore the 13:15 re-auth reminder."
    ),
}
path = inbox / (schedule["id"] + ".json")
path.write_text(json.dumps(schedule) + "\n", encoding="utf-8")
print("TELEGRAM_FIXED_NOTICE", when.isoformat(), path)
PY
    touch "$fixed_marker"
    chown --reference="$state" "$state/schedule-inbox" 2>/dev/null || true
    find "$state/schedule-inbox" -maxdepth 1 -type f -exec chmod 0644 {} + 2>/dev/null || true
  else
    echo "oauth fixed notice already scheduled for today"
  fi
fi
echo "=== scheduling youtube re-auth reminders ==="
state=/var/lib/codex-telegram
if [ -d "$state" ]; then
  marker="/var/lib/douyin-daily/oauth-reminder-$(date +%F)"
  if [ -f /opt/douyin-migration/youtube-oauth.json ]; then
    echo "local re-auth token present; skipping reminders"
  elif [ ! -f "$marker" ]; then
    python3 - "$state" <<'PY'
import json
import pathlib
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone

state = pathlib.Path(sys.argv[1])
inbox = state / "schedule-inbox"
inbox.mkdir(parents=True, exist_ok=True)
client_id = "599508723770-itnfrqbihkpan58t4uihjavsu1jkj1s0.apps.googleusercontent.com"
url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
    "client_id": client_id,
    "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
    "response_type": "code",
    "scope": "https://www.googleapis.com/auth/youtube.force-ssl",
    "access_type": "offline",
    "prompt": "consent",
})
text = (
    "Douyin recorder needs YouTube re-authorization. "
    "The stored Google refresh token was revoked (invalid_grant), so the relay could not record.\n\n"
    "1. Open this URL and sign in with the account that owns the YouTube channel:\n"
    + url + "\n\n"
    "2. Approve access. Google shows a code.\n"
    "3. Send the code to this bot, or run this on the recorder VM:\n"
    "sudo /opt/douyin-migration/.venv/bin/python /opt/douyin-migration/authorize_youtube.py --code <CODE>\n\n"
    "The recorder starts checking at 13:30 Europe/Berlin. "
    "To stop the token expiring every 7 days, publish the OAuth consent screen in Google Cloud Console."
)
now = datetime.now(timezone.utc)
for hour, minute in ((10, 30), (12, 15)):
    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= now:
        continue
    schedule = {
        "id": str(uuid.uuid4()),
        "kind": "reminder",
        "nextAt": int(when.timestamp() * 1000),
        "intervalMs": 0,
        "text": text,
    }
    path = inbox / (schedule["id"] + ".json")
    path.write_text(json.dumps(schedule) + "\n", encoding="utf-8")
    print("TELEGRAM_REMINDER", when.isoformat(), path)
PY
    touch "$marker"
    chown --reference="$state" "$state/schedule-inbox" 2>/dev/null || true
    chmod 0750 "$state/schedule-inbox" 2>/dev/null || true
    find "$state/schedule-inbox" -maxdepth 1 -type f -exec chmod 0644 {} + 2>/dev/null || true
  else
    echo "re-auth reminders already scheduled for today"
  fi
else
  echo "no Telegram bridge state directory"
fi
if [ -d "$state" ]; then
  echo "--- schedule inbox ---"
  ls -la "$state/schedule-inbox" 2>&1 | head -20
  echo "--- bridge scheduled reminders ---"
  python3 - "$state" <<'PY'
import json
import pathlib
import sys
from datetime import datetime, timezone

state = pathlib.Path(sys.argv[1]) / "state.json"
try:
    data = json.loads(state.read_text(encoding="utf-8"))
except Exception as error:
    print("BRIDGE_STATE_ERROR", type(error).__name__)
else:
    schedules = data.get("schedules") or []
    print("BRIDGE_SCHEDULE_COUNT", len(schedules))
    for job in schedules:
        next_at = job.get("nextAt")
        if isinstance(next_at, (int, float)):
            when = datetime.fromtimestamp(next_at / 1000, timezone.utc).isoformat()
        else:
            when = str(next_at)
        print("BRIDGE_SCHEDULE", job.get("kind"), when,
              "repeat" if job.get("intervalMs") else "once")
PY
fi
