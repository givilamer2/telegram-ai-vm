#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run this installer as root.' >&2
  exit 1
fi

app=/opt/codex-telegram
state=/var/lib/codex-telegram
user=codex-telegram

if [ ! -x /usr/bin/node ] || ! /usr/bin/node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)'; then
  echo 'The Telegram bridge requires Node.js 20 or newer at /usr/bin/node.' >&2
  exit 1
fi

if ! id "$user" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin "$user"
fi
install -d -o "$user" -g "$user" -m 0700 "$state"
chmod 0755 "$app"

cat > /etc/systemd/system/codex-telegram.service <<'UNIT'
[Unit]
Description=GitHub Copilot Telegram link bridge
After=network-online.target
Wants=network-online.target
ConditionPathExists=/var/lib/codex-telegram/credentials.json

[Service]
Type=simple
User=codex-telegram
Group=codex-telegram
Environment=HOME=/var/lib/codex-telegram
Environment=TELEGRAM_BRIDGE_STATE_DIR=/var/lib/codex-telegram
WorkingDirectory=/var/lib/codex-telegram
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
