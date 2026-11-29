FROM node:20-bookworm-slim

ENV NODE_ENV=production \
    TELEGRAM_BRIDGE_STATE_DIR=/var/lib/codex-telegram \
    HOME=/var/lib/codex-telegram

RUN apt-get update \
    && apt-get install -y --no-install-recommends git gh ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY runtime/package.json runtime/package-lock.json ./runtime/
RUN cd runtime && npm ci --omit=dev --no-audit --no-fund

COPY --chown=65532:65532 *.mjs transcribe.py ./

USER 65532:65532
ENTRYPOINT ["node", "bridge.mjs"]
