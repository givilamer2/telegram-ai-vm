FROM node:20-alpine

ENV NODE_ENV=production \
    TELEGRAM_BRIDGE_STATE_DIR=/var/lib/codex-telegram

WORKDIR /app
COPY --chown=65532:65532 bridge.mjs github-link.mjs telegram.mjs ./

USER 65532:65532
ENTRYPOINT ["node", "bridge.mjs"]
