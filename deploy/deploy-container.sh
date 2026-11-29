#!/bin/bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo 'Run deployment as root.' >&2
  exit 1
fi

image=${1:-}
if [[ ! "$image" =~ ^telegram-bridge:[0-9a-f]{40}$ ]]; then
  echo 'Expected image tag telegram-bridge:<40-character commit SHA>.' >&2
  exit 1
fi
if ! docker image inspect "$image" >/dev/null 2>&1; then
  echo "Docker image is not loaded: $image" >&2
  exit 1
fi

environment=/etc/codex-telegram/image.env
backup=$(mktemp)
temporary=$(mktemp /etc/codex-telegram/.image.env.XXXXXX)
had_previous=false
if [ -f "$environment" ]; then
  cp "$environment" "$backup"
  had_previous=true
fi
trap 'rm -f "$backup" "$temporary"' EXIT

rollback() {
  echo 'New container did not become ready; restoring the previous image.' >&2
  if [ "$had_previous" = true ]; then
    install -o root -g root -m 0600 "$backup" "$environment"
    systemctl daemon-reload
    if systemctl restart codex-telegram.service; then
      echo 'Previous container restored.' >&2
    else
      echo 'Previous container restart failed; inspect codex-telegram.service.' >&2
    fi
  else
    rm -f "$environment"
    systemctl stop codex-telegram.service || true
    echo 'No previous container image was configured.' >&2
  fi
  exit 1
}

install -d -o root -g root -m 0755 /etc/codex-telegram
printf 'IMAGE=%s\n' "$image" > "$temporary"
chown root:root "$temporary"
chmod 0600 "$temporary"
mv -f "$temporary" "$environment"
systemctl daemon-reload
if ! systemctl restart codex-telegram.service; then
  rollback
fi

for _ in $(seq 1 60); do
  if systemctl is-active --quiet codex-telegram.service &&
      docker inspect --format '{{.State.Running}}' codex-telegram 2>/dev/null | grep -qx true &&
      docker logs codex-telegram 2>&1 | grep -q 'Telegram bridge online:'; then
    echo "Deployed and verified $image."
    systemctl enable codex-telegram.service
    # The VM disk is small; keep only the running image so rollouts do not fill it.
    for stale in $(docker images --format '{{.Repository}}:{{.Tag}}' --filter 'reference=telegram-bridge:*'); do
      [ "$stale" = "$image" ] || docker image rm "$stale" >/dev/null 2>&1 || true
    done
    exit 0
  fi
  sleep 1
done

docker logs --tail 30 codex-telegram >&2 || true
rollback
