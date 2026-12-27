FROM node:22-bookworm-slim

ENV NODE_ENV=production \
    HOME=/var/lib/gcp-credits \
    GCP_CREDITS_HOST=127.0.0.1 \
    GCP_CREDITS_PORT=9320 \
    GCP_CREDITS_CDP_URL=http://127.0.0.1:9319 \
    GCP_CREDITS_CHROME_BIN=/usr/bin/chromium-headless-shell \
    GCP_CREDITS_CHROME_PROFILE=/var/lib/gcp-credits/profile \
    GCP_CREDITS_HEADLESS=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      ca-certificates \
      chromium-headless-shell \
      fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 994 credits \
    && useradd --system --uid 994 --gid 994 --no-create-home \
      --home-dir /var/lib/gcp-credits --shell /usr/sbin/nologin credits

WORKDIR /opt/gcp-credits
COPY gcp_credits.mjs server.mjs ./

USER 994:994
EXPOSE 9320
ENTRYPOINT ["node", "/opt/gcp-credits/server.mjs"]
