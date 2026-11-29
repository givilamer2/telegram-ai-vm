#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run this installer as root.' >&2
  exit 1
fi

app=/opt/codex-telegram
state=/var/lib/codex-telegram
user=codex-telegram

if ! id "$user" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin "$user"
fi
install -d -o "$user" -g "$user" -m 0700 "$state" "$state/workspace"
chmod 0755 "$app"
apt-get -qq update
apt-get -qq -y install --no-install-recommends docker.io gh git
systemctl enable --now docker
install -d -o root -g root -m 0755 /usr/local/sbin /etc/codex-telegram
install -o root -g root -m 0755 "$app/deploy/deploy-container.sh" /usr/local/sbin/deploy-codex-telegram

if [ ! -e "$state/providers.env" ]; then
  install -o "$user" -g "$user" -m 0600 /dev/null "$state/providers.env"
fi

if [ ! -e "$state/config.json" ]; then
  install -o "$user" -g "$user" -m 0600 /dev/null "$state/config.json"
  cat > "$state/config.json" <<'JSON'
{
  "workspace": "/var/lib/codex-telegram/workspace",
  "projectRoot": "/var/lib/codex-telegram/workspace",
  "defaultPermission": "full",
  "timeZone": "Europe/Berlin"
}
JSON
fi

cat > /etc/systemd/system/codex-telegram.service <<'UNIT'
[Unit]
Description=GitHub Copilot Telegram bridge
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target
ConditionPathExists=/etc/codex-telegram/image.env

[Service]
Type=simple
EnvironmentFile=/etc/codex-telegram/image.env
ExecStartPre=/usr/bin/docker image inspect ${IMAGE}
ExecStart=/usr/bin/docker run --rm --init --name codex-telegram --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --user USER_ID:GROUP_ID --memory=700m --pids-limit=256 --cap-drop=ALL --security-opt=no-new-privileges --log-opt max-size=10m --log-opt max-file=3 --mount type=bind,src=/var/lib/codex-telegram,dst=/var/lib/codex-telegram --env TELEGRAM_BRIDGE_STATE_DIR=/var/lib/codex-telegram --env TELEGRAM_BRIDGE_LOCK_PATH=/tmp/bridge.lock --env TELEGRAM_BRIDGE_EXPECTED_BOT=GivilCodex_20261118Bot ${IMAGE}
ExecStop=/usr/bin/docker stop --time=10 codex-telegram
ExecStopPost=-/usr/bin/docker rm -f codex-telegram
Restart=always
RestartSec=10s
UMask=0077
MemoryMax=900M
OOMPolicy=kill
CPUWeight=50
IOWeight=50
TimeoutStopSec=30s

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
sed -i "s/USER_ID:GROUP_ID/$(id -u "$user"):$(id -g "$user")/" /etc/systemd/system/codex-telegram.service
systemctl daemon-reload
systemctl enable codex-telegram.service
echo 'Docker host prepared. CI deployment will load the image and start the bridge.'
