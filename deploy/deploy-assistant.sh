#!/bin/bash
# Extract a packed assistant release and run its installer as root.
set -euo pipefail

archive=${1:-}
if [ -z "$archive" ] || [ ! -f "$archive" ]; then
  echo "Usage: deploy-assistant.sh <telegram-assistant.tar.gz>" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo 'Run deploy-assistant.sh as root.' >&2
  exit 1
fi

root=$(mktemp -d /tmp/telegram-assistant-release.XXXXXX)
cleanup() { rm -rf "$root"; }
trap cleanup EXIT

tar -xzf "$archive" -C "$root"
if [ ! -f "$root/assistant/install.sh" ] || [ ! -f "$root/zeroclaw" ]; then
  echo 'Release archive is missing assistant/install.sh or zeroclaw.' >&2
  exit 1
fi
bash "$root/assistant/install.sh" --release-root "$root" --cutover
