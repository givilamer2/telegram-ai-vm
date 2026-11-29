#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run this installer as root.' >&2
  exit 1
fi

app=/opt/codex-telegram
state=/var/lib/codex-telegram
user=codex-telegram

if [ ! -x /usr/bin/node ] || ! /usr/bin/node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit((major === 20 && minor >= 19) || (major >= 22 && (major > 22 || minor >= 12)) ? 0 : 1)'; then
  echo 'The Copilot SDK requires Node.js 20.19+ or 22.12+.' >&2
  exit 1
fi

if ! id "$user" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin "$user"
fi
install -d -o "$user" -g "$user" -m 0700 "$state" "$state/workspace"
apt-get -qq update
apt-get -qq -y install --no-install-recommends bubblewrap gh git npm python3-venv
(cd "$app/runtime" && npm ci --omit=dev --no-audit --no-fund)
chmod 0755 "$app"
chmod -R a+rX,go-w "$app/runtime"
if [ ! -e "$state/providers.env" ]; then
  install -o "$user" -g "$user" -m 0600 /dev/null "$state/providers.env"
fi

if [ ! -e "$state/config.json" ]; then
  install -o "$user" -g "$user" -m 0600 /dev/null "$state/config.json"
  cat > "$state/config.json" <<'JSON'
{
  "workspace": "/var/lib/codex-telegram/workspace",
  "defaultPermission": "full",
  "timeZone": "Europe/Berlin"
}
JSON
fi

cat > /etc/systemd/system/codex-telegram.service <<'UNIT'
[Unit]
Description=Copilot Telegram bridge
After=network-online.target
Wants=network-online.target
ConditionPathExists=/var/lib/codex-telegram/credentials.json

[Service]
Type=simple
User=codex-telegram
Group=codex-telegram
Environment=HOME=/var/lib/codex-telegram
Environment=TELEGRAM_BRIDGE_STATE_DIR=/var/lib/codex-telegram
EnvironmentFile=-/var/lib/codex-telegram/providers.env
WorkingDirectory=/var/lib/codex-telegram/workspace
ExecStart=/usr/bin/node /opt/codex-telegram/bridge.mjs
Restart=on-failure
RestartSec=5s
UMask=0077
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/codex-telegram
PrivateTmp=true
NoNewPrivileges=true
IPAddressDeny=169.254.169.254/32 fd20:ce::254/128
MemoryHigh=450M
CPUWeight=50
OOMScoreAdjust=200

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
echo 'Bridge runtime prepared. Authorization and service activation are separate.'
