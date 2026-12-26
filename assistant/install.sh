#!/bin/bash
# Install the ZeroClaw Telegram assistant on the free VM.
#
# Default: install files, render config if secrets are complete, enable units,
# but do not touch the running bridge.
# --cutover: preflight the tunnel/T3/NTNU, stop codex-telegram, start the new
#            service, verify, and roll back on failure.
set -euo pipefail

PREFIX=${ASSISTANT_PREFIX:-/opt/telegram-assistant}
STATE=${ASSISTANT_STATE:-/var/lib/telegram-assistant}
CONF=${ASSISTANT_CONF:-/etc/telegram-assistant}
SERVICE_USER=${ASSISTANT_USER:-assistant}
T3_HOST=${T3_HOST:-t3code.europe-west1-c.c.robust-helix-466315-c6.internal}
T3_USER=${T3_USER:-givilamer2}
OLD_STATE=${OLD_BRIDGE_STATE:-/var/lib/codex-telegram}
RELEASE_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ZEROCLAW_BIN=${ZEROCLAW_BIN:-}
CUTOVER=false
ROLLBACK=false

usage() {
  cat <<'EOF'
Usage: install.sh [--release-root DIR] [--cutover | --rollback]

  --release-root DIR  directory containing assistant/ (and zeroclaw unless ZEROCLAW_BIN is set)
  --cutover           stop the old bridge and start the new assistant
  --rollback          stop the new assistant and restore codex-telegram
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --release-root) RELEASE_ROOT=${2:?}; shift 2 ;;
    --cutover) CUTOVER=true; shift ;;
    --rollback) ROLLBACK=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run the installer as root.' >&2
  exit 1
fi
ZEROCLAW_BIN=${ZEROCLAW_BIN:-$RELEASE_ROOT/zeroclaw}

log() { printf '%s\n' "$*"; }

legacy_unit=/etc/systemd/system/codex-telegram.service

# The VM's stale GCP startup-script still tries to enable and restart the old
# bridge. Masking the unit makes that attempt fail harmlessly, so a reboot
# cannot bring back a second Telegram poller.
mask_legacy() {
  local state unit
  state=$(systemctl is-enabled codex-telegram.service 2>/dev/null || true)
  if [ "$state" = masked ]; then
    return 0
  fi
  if systemctl mask codex-telegram.service >/dev/null 2>&1; then
    return 0
  fi
  unit=$(systemctl show -p FragmentPath --value codex-telegram.service 2>/dev/null || true)
  case "$unit" in
    /etc/systemd/system/*)
      if [ -f "$unit" ]; then
        mv "$unit" "$unit.disabled"
        systemctl daemon-reload
        systemctl mask codex-telegram.service >/dev/null 2>&1 || true
      fi
      ;;
  esac
}

unmask_legacy() {
  systemctl unmask codex-telegram.service >/dev/null 2>&1 || true
  if [ -L "$legacy_unit" ] && [ "$(readlink "$legacy_unit")" = /dev/null ]; then
    rm -f "$legacy_unit"
  fi
  if [ -f "$legacy_unit.disabled" ]; then
    mv "$legacy_unit.disabled" "$legacy_unit"
    systemctl daemon-reload
  fi
}

stop_new() {
  systemctl stop telegram-assistant-health.timer telegram-assistant-backup.timer 2>/dev/null || true
  systemctl stop telegram-assistant-health.service telegram-assistant-backup.service 2>/dev/null || true
  systemctl stop telegram-assistant.service 2>/dev/null || true
  systemctl stop telegram-assistant-stream.service 2>/dev/null || true
  systemctl stop telegram-assistant-reactions.service 2>/dev/null || true
  systemctl stop telegram-assistant-proactive.service 2>/dev/null || true
  systemctl stop telegram-assistant-tunnel.service 2>/dev/null || true
}

rollback() {
  log 'Rolling back to codex-telegram...'
  stop_new
  systemctl disable telegram-assistant.service 2>/dev/null || true
  systemctl disable telegram-assistant-stream.service 2>/dev/null || true
  systemctl disable telegram-assistant-reactions.service 2>/dev/null || true
  systemctl disable telegram-assistant-proactive.service 2>/dev/null || true
  systemctl disable telegram-assistant-tunnel.service 2>/dev/null || true
  systemctl disable telegram-assistant-health.timer 2>/dev/null || true
  systemctl disable telegram-assistant-backup.timer 2>/dev/null || true
  unmask_legacy
  if systemctl cat codex-telegram.service >/dev/null 2>&1; then
    if systemctl enable --now codex-telegram.service; then
      log 'codex-telegram.service restored.'
    else
      log 'Failed to start codex-telegram.service.'
      return 1
    fi
  else
    log 'No codex-telegram.service found; new services are stopped.'
  fi
}

if [ "$ROLLBACK" = true ]; then
  rollback
  exit 0
fi

if [ ! -d "$RELEASE_ROOT/assistant" ] || [ ! -f "$ZEROCLAW_BIN" ]; then
  echo "Release root is incomplete: $RELEASE_ROOT (missing assistant/ or $ZEROCLAW_BIN)" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1 || ! command -v ssh >/dev/null 2>&1 || \
  ! command -v ssh-keyscan >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends python3 python3-venv openssh-client curl ca-certificates
fi

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$STATE" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0700 "$STATE" "$STATE/.ssh" \
  "$STATE/agents/assistant/workspace" "$STATE/agents/assistant/workspace/state"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0755 "$PREFIX" /var/backups/telegram-assistant
install -d -o root -g root -m 0755 "$CONF" /usr/local/sbin

for dir in scripts skills identity config systemd t3; do
  rm -rf "${PREFIX:?}/$dir.new"
  cp -a "$RELEASE_ROOT/assistant/$dir" "$PREFIX/$dir.new"
  rm -rf "${PREFIX:?}/$dir"
  mv "$PREFIX/$dir.new" "$PREFIX/$dir"
done
install -o root -g root -m 0644 "$RELEASE_ROOT/assistant/requirements.txt" "$PREFIX/requirements.txt"
if [ "$(readlink -f "$ZEROCLAW_BIN")" != /usr/local/bin/zeroclaw ]; then
  install -o root -g root -m 0755 "$ZEROCLAW_BIN" /usr/local/bin/zeroclaw
fi
install -o root -g root -m 0755 "$PREFIX/scripts/assistant-notify" /usr/local/bin/assistant-notify
install -o root -g root -m 0755 "$PREFIX/scripts/reap_chromium.py" /usr/local/bin/assistant-reap-chromium

# Housekeeping on T3 goes through the forced-command query key; the key cannot
# open a shell and the remote helper accepts only the fixed subcommands.
cat > /usr/local/bin/assistant-t3-housekeeping <<EOF
#!/bin/sh
set -eu
case "\${1:-}" in
  reap-chromium) ;;
  *) echo "usage: assistant-t3-housekeeping reap-chromium [--kill] [--all] [--json]" >&2; exit 2 ;;
esac
exec ssh -i "$STATE/.ssh/t3_query" \\
  -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 \\
  -o StrictHostKeyChecking=yes \\
  -o UserKnownHostsFile="$STATE/.ssh/known_hosts" \\
  "$T3_USER@$T3_HOST" "\$@"
EOF
chmod 0755 /usr/local/bin/assistant-t3-housekeeping
chown root:root /usr/local/bin/assistant-t3-housekeeping

# On-demand GCP credit balance via the same restricted query key. The
# proactive daemon also uses the query key directly for its hourly check.
cat > /usr/local/bin/assistant-gcp-credits <<EOF
#!/bin/sh
set -eu
if [ "\${1:-}" != "" ]; then
  echo "usage: assistant-gcp-credits" >&2
  exit 2
fi
exec ssh -i "$STATE/.ssh/t3_query" \\
  -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 \\
  -o StrictHostKeyChecking=yes \\
  -o UserKnownHostsFile="$STATE/.ssh/known_hosts" \\
  "$T3_USER@$T3_HOST" gcp-credits
EOF
chmod 0755 /usr/local/bin/assistant-gcp-credits
chown root:root /usr/local/bin/assistant-gcp-credits

# Python venv and the two calendar dependencies.
if [ ! -x "$PREFIX/venv/bin/python" ]; then
  if ! python3 -m venv "$PREFIX/venv" >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq python3-venv
    python3 -m venv "$PREFIX/venv"
  fi
fi
"$PREFIX/venv/bin/pip" install --disable-pip-version-check --no-cache-dir -q \
  -r "$PREFIX/requirements.txt"

# Secrets: migrate the old bridge's token/owner/NTNU key once, then leave the
# file alone. It is the only place runtime secrets live.
if [ ! -f "$CONF/secrets.env" ]; then
  python3 - "$OLD_STATE/credentials.json" "$OLD_STATE/state.json" \
    "$OLD_STATE/providers.env" "$CONF/secrets.env" <<'PY'
import json, os, shlex, sys
credentials, state, providers, target = sys.argv[1:5]
values = {
    "TELEGRAM_BOT_TOKEN": "",
    "NTNU_API_KEY": "",
    "T3_MCP_TOKEN": "",
    "OWNER_ID": "",
    "CALENDAR_ICS_URLS": "",
    "ASSISTANT_BACKUP_BUCKET": "",
}
try:
    values["TELEGRAM_BOT_TOKEN"] = json.load(open(credentials)).get("token", "")
except Exception:
    pass
try:
    values["OWNER_ID"] = str(json.load(open(state)).get("owner") or "")
except Exception:
    pass
try:
    for line in open(providers, encoding="utf-8"):
        if line.startswith("NTNU_API_KEY="):
            values["NTNU_API_KEY"] = line.split("=", 1)[1].strip().strip("'\"")
except Exception:
    pass
lines = [
    "# Telegram assistant secrets. Mode 0600, owner assistant.",
    "# Fill the empty values, then rerun install.sh --cutover.",
]
for key, value in values.items():
    lines.append(f"{key}={shlex.quote(value)}")
with open(target, "w", encoding="utf-8") as handle:
    handle.write("\n".join(lines) + "\n")
os.chmod(target, 0o600)
print("secrets file created (migrated token/owner/NTNU key where available)")
PY
fi
# Keep ownership correct even after a root editor rewrote the file.
chown "$SERVICE_USER:$SERVICE_USER" "$CONF/secrets.env"
chmod 0600 "$CONF/secrets.env"

# Two dedicated SSH keys: one forwards ports only, one runs the query wrapper.
make_key() {
  local path=$1 comment=$2
  if [ ! -f "$path" ]; then
    ssh-keygen -q -t ed25519 -N '' -f "$path" -C "$comment"
  fi
  chown "$SERVICE_USER:$SERVICE_USER" "$path" "$path.pub"
  chmod 0600 "$path"
  chmod 0644 "$path.pub"
}
make_key "$STATE/.ssh/t3_tunnel" assistant-tunnel@free-vm
make_key "$STATE/.ssh/t3_query" assistant-query@free-vm
if [ ! -s "$STATE/.ssh/known_hosts" ] || ! ssh-keygen -F "$T3_HOST" -f "$STATE/.ssh/known_hosts" >/dev/null 2>&1; then
  ssh-keyscan -H "$T3_HOST" >> "$STATE/.ssh/known_hosts" 2>/dev/null || true
  chown "$SERVICE_USER:$SERVICE_USER" "$STATE/.ssh/known_hosts"
  chmod 0600 "$STATE/.ssh/known_hosts"
fi

# The NTNU URL keeps the hostname for TLS SNI, but must resolve to the local
# SSH forward (127.0.0.1:8443), not the public NTNU address.
if ! grep -qE '^[[:space:]]*127\.0\.0\.1[[:space:]]+llm\.hpc\.ntnu\.no([[:space:]]|$)' /etc/hosts; then
  printf '\n# Telegram assistant: route NTNU through the T3 SSH tunnel\n127.0.0.1 llm.hpc.ntnu.no\n' >> /etc/hosts
fi

# Identity and the shared skills mount. Code-owned prompt files are refreshed on
# every install so a deploy cannot leave the bot running stale instructions;
# user and memory files are seeded once and then left alone. Keep a timestamped
# backup whenever a refresh replaces a file the bot may have edited.
IDENTITY_REFRESH="IDENTITY.md SOUL.md TOOLS.md AGENTS.md HEARTBEAT.md"
IDENTITY_SEED="USER.md MEMORY.md"
for file in $IDENTITY_REFRESH; do
  target="$STATE/agents/assistant/workspace/$file"
  if [ -e "$target" ] && ! cmp -s "$PREFIX/identity/$file" "$target"; then
    cp -a "$target" "$target.bak.$(date +%s)"
  fi
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0600 "$PREFIX/identity/$file" "$target"
done
for file in $IDENTITY_SEED; do
  if [ ! -e "$STATE/agents/assistant/workspace/$file" ]; then
    install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0600 "$PREFIX/identity/$file" \
      "$STATE/agents/assistant/workspace/$file"
  fi
done
if [ -e "$STATE/agents/assistant/workspace/skills" ] && [ ! -L "$STATE/agents/assistant/workspace/skills" ]; then
  mv "$STATE/agents/assistant/workspace/skills" "$STATE/agents/assistant/workspace/skills.local.$(date +%s)"
fi
ln -sfn "$PREFIX/skills" "$STATE/agents/assistant/workspace/skills"
chown -h "$SERVICE_USER:$SERVICE_USER" "$STATE/agents/assistant/workspace/skills"

if [ ! -f "$CONF/calendars.json" ]; then
  printf '[]\n' > "$CONF/calendars.json"
fi
chown "$SERVICE_USER:$SERVICE_USER" "$CONF/calendars.json"
chmod 0600 "$CONF/calendars.json"
if [ ! -f "$STATE/agents/assistant/workspace/state/watches.json" ]; then
  printf '[]\n' > "$STATE/agents/assistant/workspace/state/watches.json"
fi
chown "$SERVICE_USER:$SERVICE_USER" "$STATE/agents/assistant/workspace/state/watches.json"
chmod 0600 "$STATE/agents/assistant/workspace/state/watches.json"
if [ ! -f "$CONF/telegram-stream.json" ]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0600 \
    "$PREFIX/config/telegram-stream.example.json" "$CONF/telegram-stream.json"
fi
chown "$SERVICE_USER:$SERVICE_USER" "$CONF/telegram-stream.json"
chmod 0600 "$CONF/telegram-stream.json"

# Render config only when all required secrets are present.
secret_present() {
  local key=$1 value
  value=$(sed -n "s/^${key}=//p" "$CONF/secrets.env" | head -1)
  value=${value#\'}
  value=${value%\'}
  [ -n "$value" ]
}
have_secrets=true
for key in TELEGRAM_BOT_TOKEN NTNU_API_KEY T3_MCP_TOKEN OWNER_ID; do
  if ! secret_present "$key"; then
    have_secrets=false
  fi
done
if [ "$have_secrets" = true ]; then
  if [ -f "$STATE/config.toml" ]; then
    cp -a "$STATE/config.toml" "$STATE/config.toml.bak"
  fi
  "$PREFIX/venv/bin/python" "$PREFIX/scripts/render_config.py" \
    --template "$PREFIX/config/config.toml.template" \
    --output "$STATE/config.toml" \
    --secrets "$CONF/secrets.env" \
    --t3-policy "$PREFIX/config/tools-policy.json" \
    --timezone Europe/Oslo \
    --t3-host "$T3_HOST" \
    --t3-user "$T3_USER"
  chown "$SERVICE_USER:$SERVICE_USER" "$STATE/config.toml"
  chmod 0600 "$STATE/config.toml"

  # A root-run `channel doctor` used to leave runtime-trace.jsonl owned by
  # root. The service user then could not append to it, so tracing stopped and
  # telegram-assistant-reactions crash-looped on the unreadable file.
  if [ -d "$STATE/data/state" ]; then
    find "$STATE/data/state" -maxdepth 1 -type f \
      -exec chown "$SERVICE_USER:$SERVICE_USER" {} + 2>/dev/null || true
  fi

  # The scheduled digest jobs were removed with quiet hours. The
  # calendar-digest skill remains available on demand.
else
  log 'Secrets are incomplete; config.toml was not rendered.'
  log "Edit $CONF/secrets.env, then rerun this installer."
fi

for unit in telegram-assistant.service telegram-assistant-stream.service \
  telegram-assistant-tunnel.service \
  telegram-assistant-proactive.service telegram-assistant-reactions.service \
  telegram-assistant-health.service telegram-assistant-health.timer \
  telegram-assistant-backup.service telegram-assistant-backup.timer; do
  install -o root -g root -m 0644 "$PREFIX/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload

log "Installed in $PREFIX. State: $STATE."
log 'T3 public keys (authorize these on the T3 VM):'
log "  tunnel: $(cat "$STATE/.ssh/t3_tunnel.pub")"
log "  query:  $(cat "$STATE/.ssh/t3_query.pub")"

if [ "$CUTOVER" != true ]; then
  log 'Install-only mode. The old bridge is untouched.'
  log 'Next: authorize the public keys on T3, add T3_MCP_TOKEN, then run --cutover.'
  exit 0
fi

# --- preflight (does not touch the old bridge) --------------------------------
if [ "$have_secrets" != true ]; then
  echo 'Cannot cut over: secrets are incomplete.' >&2
  exit 1
fi
if [ ! -s "$STATE/.ssh/t3_tunnel" ] || [ ! -s "$STATE/.ssh/t3_query" ]; then
  echo 'Cannot cut over: SSH keys are missing.' >&2
  exit 1
fi

systemctl restart telegram-assistant-tunnel.service
sleep 3
if ! ssh -i "$STATE/.ssh/t3_query" -o IdentitiesOnly=yes -o BatchMode=yes \
  -o ConnectTimeout=10 -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$STATE/.ssh/known_hosts" \
  "$T3_USER@$T3_HOST" ping 2>/dev/null | grep -q '"ok":true'; then
  echo 'Cannot cut over: the T3 query key is not authorized or T3 is down.' >&2
  systemctl stop telegram-assistant-tunnel.service || true
  exit 1
fi

T3_TOKEN=$(sed -n 's/^T3_MCP_TOKEN=//p' "$CONF/secrets.env" | head -1 | tr -d "'\"")
mcp_code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
  -X POST http://127.0.0.1:3773/mcp \
  -H "Authorization: Bearer $T3_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"installer","version":"1"}}}' || true)
if [ "$mcp_code" != '200' ]; then
  echo "Cannot cut over: T3 MCP initialize returned $mcp_code." >&2
  systemctl stop telegram-assistant-tunnel.service || true
  exit 1
fi

ntnu_code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
  https://llm.hpc.ntnu.no:8443/v1/models || true)
if [ "$ntnu_code" != '401' ] && [ "$ntnu_code" != '200' ]; then
  echo "Cannot cut over: NTNU forward returned $ntnu_code." >&2
  systemctl stop telegram-assistant-tunnel.service || true
  exit 1
fi
log 'Preflight passed: T3 query, T3 MCP, NTNU forward.'

# --- cutover ------------------------------------------------------------------
if systemctl cat codex-telegram.service >/dev/null 2>&1 || \
  [ -f "$legacy_unit" ] || [ -f "$legacy_unit.disabled" ]; then
  systemctl stop codex-telegram.service 2>/dev/null || true
  systemctl disable codex-telegram.service >/dev/null 2>&1 || true
  mask_legacy
  log 'Stopped and masked codex-telegram.service.'
fi
systemctl enable telegram-assistant-tunnel.service telegram-assistant-proactive.service \
  telegram-assistant-stream.service telegram-assistant-reactions.service \
  telegram-assistant.service telegram-assistant-health.timer \
  telegram-assistant-backup.timer >/dev/null
systemctl restart telegram-assistant-stream.service
systemctl restart telegram-assistant-proactive.service
systemctl restart telegram-assistant.service
systemctl restart telegram-assistant-reactions.service
systemctl start telegram-assistant-health.timer telegram-assistant-backup.timer

ready=false
for _ in $(seq 1 60); do
  if systemctl is-active --quiet telegram-assistant.service &&
    curl -fsS -m 3 http://127.0.0.1:8082/health >/dev/null 2>&1 &&
    curl -fsS -m 3 http://127.0.0.1:7788/health >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
if [ "$ready" != true ]; then
  echo 'New assistant did not become healthy.' >&2
  journalctl -u telegram-assistant.service -n 40 --no-pager >&2 || true
  rollback
  exit 1
fi

# Run the doctor as the service user: ZeroClaw opens the runtime trace while
# it loads the config, and running it as root would create a root-owned file
# that the service and the reactions watcher cannot read on the next start.
if ! timeout 30 runuser --user "$SERVICE_USER" -- env HOME="$STATE" \
  ASSISTANT_CONFIG_DIR="$STATE" \
  ASSISTANT_STATE_DIR="$STATE/agents/assistant/workspace/state" \
  /usr/local/bin/zeroclaw --config-dir "$STATE" channel doctor >/dev/null 2>&1; then
  echo 'Telegram channel doctor failed.' >&2
  rollback
  exit 1
fi
log 'Cutover complete: telegram-assistant is healthy and Telegram is reachable.'
log 'To go back: install.sh --rollback'
