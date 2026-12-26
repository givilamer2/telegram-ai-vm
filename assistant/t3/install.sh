#!/bin/bash
# One-time T3-side setup for the Telegram assistant.
# Run as root on the T3 VM. Does not touch T3 Code, its service, or the VPN.
set -euo pipefail

T3_USER=${T3_USER:-givilamer2}
T3_HOME=$(getent passwd "$T3_USER" | cut -d: -f6 || true)
if [ -z "${T3_HOME:-}" ] || [ ! -d "$T3_HOME" ]; then
  echo "T3 user not found: $T3_USER" >&2
  exit 1
fi
QUERY_SCRIPT=${QUERY_SCRIPT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../scripts" && pwd)/assistant_t3_query.py}
NOTIFY_FINDING_SCRIPT=${NOTIFY_FINDING_SCRIPT:-$(dirname "$QUERY_SCRIPT")/notify_finding.py}
REAPER_SCRIPT=${REAPER_SCRIPT:-$(dirname "$QUERY_SCRIPT")/reap_chromium.py}
GCP_CREDITS_SCRIPT=${GCP_CREDITS_SCRIPT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gcp_credits.mjs}
PROJECTS_JSON=${PROJECTS_JSON:-/etc/telegram-assistant/t3-projects.json}
PROJECTS=${T3_PROJECTS:-"$T3_HOME/telegram-ai-vm $T3_HOME/ntnu-campus-ai-studio $T3_HOME/.t3/scratch"}
SKILLS_DIR=${SKILLS_DIR:-}
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if [ -z "$SKILLS_DIR" ] && [ -d "$SCRIPT_DIR/../skills" ]; then
  SKILLS_DIR=$(cd "$SCRIPT_DIR/../skills" && pwd)
fi
TUNNEL_PUB=
QUERY_PUB=

usage() {
  cat <<'EOF'
Usage: install.sh [--tunnel-pub FILE] [--query-pub FILE] [--projects "PATH ..."]

  --tunnel-pub FILE  public key from the bot's t3_tunnel key
  --query-pub FILE   public key from the bot's t3_query key
  --projects "..."   space-separated project paths to poll
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tunnel-pub) TUNNEL_PUB=${2:?}; shift 2 ;;
    --query-pub) QUERY_PUB=${2:?}; shift 2 ;;
    --projects) PROJECTS=${2:?}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run this installer as root on the T3 VM.' >&2
  exit 1
fi
if [ ! -f "$QUERY_SCRIPT" ]; then
  echo "Query script not found: $QUERY_SCRIPT" >&2
  exit 1
fi
if [ ! -f "$REAPER_SCRIPT" ]; then
  echo "Chromium reaper not found: $REAPER_SCRIPT" >&2
  exit 1
fi
if [ ! -f "$NOTIFY_FINDING_SCRIPT" ]; then
  echo "Finding notifier not found: $NOTIFY_FINDING_SCRIPT" >&2
  exit 1
fi
if [ ! -f "$GCP_CREDITS_SCRIPT" ]; then
  echo "GCP credits helper not found: $GCP_CREDITS_SCRIPT" >&2
  exit 1
fi

install -o root -g root -m 0755 "$QUERY_SCRIPT" /usr/local/bin/assistant-t3-query
install -o root -g root -m 0755 "$NOTIFY_FINDING_SCRIPT" /usr/local/bin/assistant-notify-finding
install -o root -g root -m 0755 "$REAPER_SCRIPT" /usr/local/bin/assistant-reap-chromium
install -o root -g root -m 0755 "$GCP_CREDITS_SCRIPT" /usr/local/bin/assistant-gcp-credits.mjs
install -d -o root -g root -m 0755 /etc/telegram-assistant

python3 - "$PROJECTS_JSON" "$PROJECTS" <<'PY'
import json, sys
target, raw = sys.argv[1], sys.argv[2]
projects = [item for item in raw.split() if item]
try:
    current = json.load(open(target))
except Exception:
    current = {}
existing = current.get("projects", []) if isinstance(current, dict) else []
merged = list(dict.fromkeys([*existing, *projects]))
with open(target, "w", encoding="utf-8") as handle:
    json.dump({"projects": merged}, handle, indent=2)
    handle.write("\n")
print("projects:", ", ".join(merged) or "(none)")
PY
chmod 0644 "$PROJECTS_JSON"

install -d -o "$T3_USER" -g "$T3_USER" -m 0755 "$T3_HOME/.assistant" \
  "$T3_HOME/.assistant/outbox" "$T3_HOME/.assistant/outbox/sent"

# Mount the shared skills into each project's T3-native .fx/skills root.
if [ -n "${SKILLS_DIR:-}" ] && [ -d "$SKILLS_DIR" ]; then
  for project in $PROJECTS; do
    [ -d "$project" ] || continue
    install -d -o "$T3_USER" -g "$T3_USER" -m 0755 "$project/.fx/skills"
    for skill in "$SKILLS_DIR"/*/; do
      [ -f "$skill/SKILL.md" ] || continue
      grep -qi '^surfaces:.*t3' "$skill/SKILL.md" || continue
      name=$(basename "$skill")
      ln -sfn "$skill" "$project/.fx/skills/$name"
      chown -h "$T3_USER:$T3_USER" "$project/.fx/skills/$name"
    done
    echo "linked shared skills into $project/.fx/skills"
  done
fi
install -d -o "$T3_USER" -g "$T3_USER" -m 0700 "$T3_HOME/.ssh"
touch "$T3_HOME/.ssh/authorized_keys"
chown "$T3_USER:$T3_USER" "$T3_HOME/.ssh/authorized_keys"
chmod 0600 "$T3_HOME/.ssh/authorized_keys"

append_key() {
  local file=$1 restrictions=$2 label=$3 body
  [ -n "$file" ] || return 0
  if [ ! -s "$file" ]; then
    echo "Public key file is empty: $file" >&2
    return 1
  fi
  body=$(awk '{print $1" "$2}' "$file" | head -1)
  if grep -qF "$body" "$T3_HOME/.ssh/authorized_keys"; then
    echo "$label key already authorized."
    return 0
  fi
  printf '%s %s\n' "$restrictions" "$(cat "$file")" >> "$T3_HOME/.ssh/authorized_keys"
  echo "$label key authorized."
}

append_key "$TUNNEL_PUB" \
  'restrict,port-forwarding,permitopen="127.0.0.1:3773",permitopen="llm.hpc.ntnu.no:443"' \
  'Tunnel'
append_key "$QUERY_PUB" \
  'command="/usr/local/bin/assistant-t3-query",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding' \
  'Query'
chown "$T3_USER:$T3_USER" "$T3_HOME/.ssh/authorized_keys"
chmod 0600 "$T3_HOME/.ssh/authorized_keys"

echo
echo 'T3 side installed. Next:'
echo '1. Mint a full-access MCP token as the T3 user:'
echo "   python3 $SCRIPT_DIR/mint-mcp-token.py --output ~/.assistant/t3-mcp-token"
echo '   (a plain t3 auth session issue token is capped at approval-required)'
echo '2. Add it as T3_MCP_TOKEN in /etc/telegram-assistant/secrets.env on the bot VM.'
echo '3. Rerun the bot installer with --cutover.'
