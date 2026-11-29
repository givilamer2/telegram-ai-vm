#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run image loading as root.' >&2
  exit 1
fi

archive=${1:-}
if [ -z "$archive" ] || [ ! -f "$archive" ]; then
  echo 'Usage: load-image.sh <image-archive>' >&2
  exit 1
fi

# The VM disk is small, so drop superseded bridge images before unpacking the
# new one. The running image is kept so a failed load leaves the service intact.
running=$(docker inspect --format '{{.Config.Image}}' codex-telegram 2>/dev/null || true)
for image in $(docker images --format '{{.Repository}}:{{.Tag}}' --filter 'reference=telegram-bridge:*'); do
  if [ "$image" != "$running" ]; then
    docker image rm "$image" >/dev/null 2>&1 || true
  fi
done

docker load --input "$archive"
