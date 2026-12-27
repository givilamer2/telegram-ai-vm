FROM python:3.12-slim-bookworm

ARG ZEROCLAW_VERSION=v0.9.0
ARG ZEROCLAW_SHA256=bcc8363bb132dd2b3ebe6bfd123f4b1735c2d42323d505444d5025168b5dc748

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/var/lib/telegram-assistant

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      openssh-client \
      procps \
      tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL --retry 3 -o /tmp/zeroclaw.tar.gz \
      "https://github.com/zeroclaw-labs/zeroclaw/releases/download/${ZEROCLAW_VERSION}/zeroclaw-aarch64-unknown-linux-musl.tar.gz"; \
    echo "${ZEROCLAW_SHA256}  /tmp/zeroclaw.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/zeroclaw.tar.gz -C /tmp zeroclaw; \
    install -o root -g root -m 0755 /tmp/zeroclaw /usr/local/bin/zeroclaw; \
    rm -f /tmp/zeroclaw /tmp/zeroclaw.tar.gz

RUN groupadd --system --gid 994 assistant \
    && useradd --system --uid 994 --gid 994 --no-create-home \
      --home-dir /var/lib/telegram-assistant --shell /usr/sbin/nologin assistant \
    && install -d -o assistant -g assistant -m 0700 /var/lib/telegram-assistant

WORKDIR /opt/telegram-assistant

COPY requirements.txt ./
RUN pip install --disable-pip-version-check --no-cache-dir -q -r requirements.txt

COPY scripts ./scripts
COPY web ./web
COPY skills ./skills
COPY identity ./identity
COPY config ./config
COPY t3 ./t3

RUN set -eux; \
    rm -rf scripts/__pycache__ t3/__pycache__; \
    install -o root -g root -m 0755 scripts/assistant-notify /usr/local/bin/assistant-notify; \
    install -o root -g root -m 0755 scripts/reap_chromium.py /usr/local/bin/assistant-reap-chromium; \
    printf '%s\n' \
      '#!/bin/sh' \
      'set -eu' \
      'if [ "${1:-}" != "" ]; then' \
      '  echo "usage: assistant-gcp-credits" >&2' \
      '  exit 2' \
      'fi' \
      'exec curl -fsS "${GCP_CREDITS_URL:-http://127.0.0.1:9320/credits}"' \
      > /usr/local/bin/assistant-gcp-credits; \
    chmod 0755 /usr/local/bin/assistant-gcp-credits; \
    chown -R root:root /opt/telegram-assistant; \
    chmod -R a-w /opt/telegram-assistant

USER assistant
