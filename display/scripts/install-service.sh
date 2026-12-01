#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DISPLAY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
NODE="$(command -v node)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
ENV_FILE="$HOME/.config/agent-display/env"

if [[ ! -x "$NODE" ]]; then
  echo "node not found" >&2
  exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing $ENV_FILE" >&2
  echo "Run: node $DISPLAY_DIR/scripts/init.mjs" >&2
  exit 1
fi

mkdir -p "$UNIT_DIR"

cat >"$UNIT_DIR/agent-display.service" <<EOF
[Unit]
Description=T3 tactical board (agent-display live theme)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$DISPLAY_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$NODE $DISPLAY_DIR/server.mjs
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=default.target
EOF

cat >"$UNIT_DIR/agent-display-tunnel.service" <<EOF
[Unit]
Description=Public HTTPS tunnel for the T3 tactical board
After=network-online.target agent-display.service
Wants=agent-display.service

[Service]
Type=simple
WorkingDirectory=$DISPLAY_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$NODE $DISPLAY_DIR/scripts/tunnel.mjs
Restart=always
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=default.target
EOF

cat >"$UNIT_DIR/agent-display-refresh.service" <<EOF
[Unit]
Description=Refresh the T3 MCP token for the tactical board

[Service]
Type=oneshot
WorkingDirectory=$DISPLAY_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$NODE $DISPLAY_DIR/scripts/init.mjs --refresh
NoNewPrivileges=yes
PrivateTmp=yes
EOF

cat >"$UNIT_DIR/agent-display-refresh.timer" <<EOF
[Unit]
Description=Daily T3 MCP token check for the tactical board

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=30m

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now agent-display.service
systemctl --user enable --now agent-display-tunnel.service
systemctl --user enable --now agent-display-refresh.timer

echo
echo "Installed and started:"
echo "  systemctl --user status agent-display.service"
echo "  systemctl --user status agent-display-tunnel.service"
 echo "  systemctl --user list-timers agent-display-refresh.timer"
echo "  journalctl --user -u agent-display -u agent-display-tunnel -f"
echo
echo "State: $HOME/.local/state/agent-display/public-url.json"
