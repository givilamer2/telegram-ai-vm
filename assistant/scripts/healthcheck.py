#!/usr/bin/env python3
"""Check the assistant's local dependencies and alert once per hour on failure."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
from assistant_common import (  # noqa: E402
    CONFIG_DIR,
    STATE_DIR,
    atomic_write_json,
    load_json,
    log,
    utc_now,
)

HEALTH_ATTENTION_ID = "assistant-health"


def port_open(host: str, port: int, timeout: float = 3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def process_running() -> bool:
    try:
        result = subprocess.run(
            ["pgrep", "-f", r"zeroclaw.*daemon"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def check() -> list[dict]:
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    add("state_dir", STATE_DIR.is_dir() and os.access(STATE_DIR, os.W_OK), str(STATE_DIR))
    add("config", (CONFIG_DIR / "config.toml").is_file(), str(CONFIG_DIR / "config.toml"))
    add("zeroclaw", process_running(), "zeroclaw daemon")
    add("stream_proxy", port_open("127.0.0.1", 8082), "127.0.0.1:8082")
    add("t3_mcp", port_open("127.0.0.1", 3773), "127.0.0.1:3773")
    add("copilot_api", port_open("api.githubcopilot.com", 443), "api.githubcopilot.com:443")
    add("disk", shutil.disk_usage("/").free > 512 * 1024 * 1024, ">512 MB free")
    return checks


def alert_once(failures: list[dict]) -> None:
    path = STATE_DIR / "health-last-alert.json"
    last = load_json(path, {})
    previous = None
    if isinstance(last, dict) and last.get("at"):
        try:
            previous = datetime.fromisoformat(str(last["at"]).replace("Z", "+00:00"))
        except ValueError:
            previous = None
    now = utc_now()
    if previous and now - previous < timedelta(hours=1):
        return
    detail = "\n".join(
        f"- {item['name']}: {item['detail']}" for item in failures
    )
    attention.upsert_item(
        {
            "id": HEALTH_ATTENTION_ID,
            "category": "Quota / Health Warnings",
            "title": "Assistant health check failed",
            "detail": detail,
            "url": "",
            "severity": "urgent",
            "source": "healthcheck",
            "notify": True,
        },
        state_dir=STATE_DIR,
        now=now,
    )
    atomic_write_json(path, {"at": now.isoformat()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    checks = check()
    failures = [item for item in checks if not item["ok"]]
    if args.json:
        print(json.dumps({"checks": checks, "ok": not failures}, indent=2))
    else:
        for item in checks:
            print(f"{'ok ' if item['ok'] else 'err'} {item['name']:<14} {item['detail']}")
    if failures and args.notify:
        alert_once(failures)
    elif not failures:
        try:
            attention.resolve_item(
                HEALTH_ATTENTION_ID,
                state_dir=STATE_DIR,
            )
            (STATE_DIR / "health-last-alert.json").unlink(missing_ok=True)
        except Exception as error:
            log(f"health attention resolve failed: {error}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
