#!/usr/bin/env python3
"""Deterministic T3 outbox forwarder and optional thread sentinel.

Runs on the free VM and polls the T3 VM through the restricted SSH query key.
Outbox alerts (for example verified bug findings) are always forwarded; T3
thread state messages are opt-in via T3_THREAD_NOTIFICATIONS=1. No LLM is involved.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import STATE_DIR, atomic_write_json, log, notify, sqlite_connect  # noqa: E402

DEFAULT_QUERY = (
    "ssh -i /var/lib/telegram-assistant/.ssh/t3_query "
    "-o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 "
    "-o ServerAliveInterval=15 givilamer2@t3code.europe-west1-c.c.robust-helix-466315-c6.internal"
)
THREAD_STATUSES = {
    "preparing",
    "queued",
    "starting",
    "running",
    "waiting",
    "completed",
    "interrupted",
    "failed",
    "cancelled",
    "rolled_back",
}
URGENT_STATUSES = {"waiting", "failed", "interrupted", "rolled_back"}


def query_command() -> list[str]:
    return shlex.split(os.environ.get("T3_QUERY_CMD", DEFAULT_QUERY))


def clean_text(value: str, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def telegram_safe(text: str) -> str:
    """Drop custom-scheme T3 links that Telegram cannot render."""
    return re.sub(r"\[([^]]*)\]\(t3-thread://[^)]+\)", r"\1", text)


def clean_detail(value: str, limit: int = 600) -> str:
    """Keep the useful shape of a T3 message without raw Markdown noise."""
    raw = telegram_safe((value or "").replace("\r\n", "\n")).strip()
    lines: list[str] = []
    for line in raw.splitlines():
        line = re.sub(r"^\s*[-*]\s+", "• ", line.strip())
        line = re.sub(r"^#{1,6}\s+", "", line)
        if line:
            lines.append(line)
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def query(verb: str, *, timeout: int = 60):
    command = [*query_command(), *shlex.split(verb)]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"T3 query failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(
            f"T3 query returned {result.returncode}: {detail[:300]}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"T3 query returned invalid JSON: {error}") from error
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    return payload


def open_db(path: Path) -> sqlite3.Connection:
    connection = sqlite_connect(path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            thread_id TEXT PRIMARY KEY,
            status TEXT,
            updated_at TEXT,
            blocked INTEGER NOT NULL DEFAULT 0,
            pending INTEGER NOT NULL DEFAULT 0,
            notified_key TEXT,
            notified_at TEXT
        )
        """
    )
    connection.commit()
    return connection


def thread_summary(thread_id: str, query_fn=query) -> str:
    try:
        detail = query_fn(f"thread {thread_id}")
    except RuntimeError as error:
        log(f"cannot read thread {thread_id}: {error}")
        return ""
    messages = detail.get("messages", []) if isinstance(detail, dict) else []
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("text"):
            return telegram_safe(clean_text(str(message["text"])))
    return ""


def format_thread(thread: dict, detail: str, pending: int) -> str:
    title = telegram_safe(clean_text(str(thread.get("title") or "your task"), 120))
    status = str(thread.get("status") or "unknown")
    link = str(thread.get("link") or "")
    if pending > 0:
        headline = f"I need your input ({pending} question{'s' if pending != 1 else ''})"
    elif status == "waiting" or thread.get("blockedOnThreadWait"):
        headline = "I'm waiting on you"
    elif status == "completed":
        headline = "Done"
    elif status == "failed":
        headline = "I couldn't finish that"
    elif status == "interrupted":
        headline = "I stopped that"
    elif status == "rolled_back":
        headline = "I rolled that back"
    elif status == "cancelled":
        headline = "I cancelled that"
    else:
        headline = "Update"
    lines = [f"**{headline}** — **{title}**"]
    # Completed tasks need the short result, not just "Done": the outcome is
    # often a URL or a decision the owner must see. Keep it to a few lines.
    if detail:
        lines.append(clean_detail(detail, 300 if status == "completed" else 600))
    # Telegram cannot open the t3-thread:// custom scheme. Only real web links
    # are safe to expose, and only when they help the user act.
    if link.startswith(("http://", "https://")):
        lines.append(f"[Open]({link})")
    return "\n".join(lines)


def key_for(thread: dict, pending: int) -> str:
    # latestRunId only changes when a new run starts. updatedAt also changes on
    # metadata edits/opens, which used to re-queue the same "Done" message.
    run_key = thread.get("latestRunId") or thread.get("updatedAt") or ""
    return "|".join(
        [
            str(thread.get("status") or ""),
            str(run_key),
            "1" if thread.get("blockedOnThreadWait") else "0",
            str(pending),
        ]
    )


def thread_notifications_enabled() -> bool:
    """T3 thread state messages are opt-in; outbox forwarding is always on."""
    return os.environ.get("T3_THREAD_NOTIFICATIONS", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def run_once(
    *,
    db: sqlite3.Connection,
    notify_fn=notify,
    query_fn=query,
    baseline: bool | None = None,
    dry_run: bool = False,
    thread_notifications: bool | None = None,
) -> dict:
    if thread_notifications is None:
        thread_notifications = thread_notifications_enabled()
    stats = {"seen": 0, "notified": 0, "baselined": 0, "errors": 0}
    threads = []
    threads_loaded = False
    try:
        threads = query_fn("threads")
        if not isinstance(threads, list):
            raise RuntimeError("threads query did not return a list")
        threads_loaded = True
    except RuntimeError as error:
        log(f"threads query failed: {error}")
        stats["errors"] += 1
        threads = []
    if thread_notifications:
        existing_count = db.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
        if baseline is None:
            baseline = existing_count == 0

        for thread in threads:
            if not isinstance(thread, dict) or not thread.get("threadId"):
                continue
            thread_id = str(thread["threadId"])
            status = str(thread.get("status") or "")
            if status not in THREAD_STATUSES:
                continue
            stats["seen"] += 1
            updated = str(thread.get("updatedAt") or "")
            blocked = bool(thread.get("blockedOnThreadWait"))
            pending = int(thread.get("pendingRequestCount") or 0)
            key = key_for(thread, pending)
            row = db.execute(
                "SELECT notified_key FROM threads WHERE thread_id = ?", (thread_id,)
            ).fetchone()

            if baseline and not (blocked or pending > 0 or status in URGENT_STATUSES):
                db.execute(
                    """
                    INSERT INTO threads
                      (thread_id, status, updated_at, blocked, pending, notified_key, notified_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(thread_id) DO UPDATE SET
                      status=excluded.status, updated_at=excluded.updated_at,
                      blocked=excluded.blocked, pending=excluded.pending
                    """,
                    (thread_id, status, updated, int(blocked), pending, key),
                )
                stats["baselined"] += 1
                continue

            if row and row["notified_key"] == key:
                continue

            should_notify = (
                blocked
                or pending > 0
                or status in URGENT_STATUSES
                or status == "completed"
            )
            priority = "urgent" if (blocked or pending > 0 or status in URGENT_STATUSES) else "normal"
            if should_notify:
                detail = thread_summary(thread_id, query_fn)
                text = format_thread(thread, detail, pending)
                if dry_run:
                    print(f"[dry-run sentinel:{priority}] {text}")
                    ok = True
                else:
                    ok = notify_fn(text, priority=priority)
                if ok:
                    stats["notified"] += 1
                    db.execute(
                        """
                        INSERT INTO threads
                          (thread_id, status, updated_at, blocked, pending, notified_key, notified_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(thread_id) DO UPDATE SET
                          status=excluded.status, updated_at=excluded.updated_at,
                          blocked=excluded.blocked, pending=excluded.pending,
                          notified_key=excluded.notified_key, notified_at=excluded.notified_at
                        """,
                        (
                            thread_id,
                            status,
                            updated,
                            int(blocked),
                            pending,
                            key,
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                else:
                    stats["errors"] += 1
            else:
                db.execute(
                    """
                    INSERT INTO threads
                      (thread_id, status, updated_at, blocked, pending, notified_key, notified_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(thread_id) DO UPDATE SET
                      status=excluded.status, updated_at=excluded.updated_at,
                      blocked=excluded.blocked, pending=excluded.pending,
                      notified_key=excluded.notified_key
                    """,
                    (thread_id, status, updated, int(blocked), pending, key),
                )
            db.commit()

    # Keep a compact snapshot for the morning brief and status questions even
    # when thread notifications are off; the public dashboard reads it.
    if threads_loaded:
        if not thread_notifications:
            stats["seen"] = sum(
                1
                for thread in threads
                if isinstance(thread, dict)
                and thread.get("threadId")
                and str(thread.get("status") or "") in THREAD_STATUSES
            )
        atomic_write_json(
            STATE_DIR / "t3.json",
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "threads": threads,
                "stats": stats,
            },
        )

    # Outbox items are results from T3-built tools. Ack only after a send.
    try:
        items = query_fn("outbox")
    except RuntimeError as error:
        log(f"outbox query failed: {error}")
        items = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            payload = item.get("payload")
            if isinstance(payload, dict) and payload.get("kind") == "bug_found":
                status = str(payload.get("status") or "").strip().lower()
                submission_url = str(payload.get("submission_url") or "").strip()
                evidence = str(payload.get("evidence") or "")
                if not (
                    status == "submitted"
                    and submission_url.startswith(("http://", "https://"))
                    and "/submitted/" in evidence
                ):
                    log(f"outbox skipped non-submitted bug alert {item['name']}")
                    try:
                        query_fn(f"outbox-ack {item['name']}")
                    except RuntimeError as error:
                        log(f"outbox ack failed for {item['name']}: {error}")
                    continue
            if isinstance(payload, dict):
                text = str(payload.get("text") or payload.get("message") or "").strip()
                title = str(payload.get("title") or "").strip()
                priority = str(payload.get("priority") or "normal")
                url = str(payload.get("url") or "").strip()
                if title and title not in text:
                    text = f"{title}\n{text}"
                if url:
                    text = f"{text}\n{url}" if text else url
            else:
                text = str(payload or "").strip()
                priority = "normal"
            if not text:
                continue
            if dry_run:
                print(f"[dry-run outbox:{priority}] {text}")
                ok = True
            else:
                ok = notify_fn(text, priority=priority)
            if ok:
                try:
                    query_fn(f"outbox-ack {item['name']}")
                except RuntimeError as error:
                    log(f"outbox ack failed for {item['name']}: {error}")
                stats["notified"] += 1
            else:
                stats["errors"] += 1
    db.commit()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--baseline", dest="baseline", action="store_true", default=None)
    parser.add_argument("--no-baseline", dest="baseline", action="store_false")
    parser.add_argument("--interval", type=int, default=int(os.environ.get("SENTINEL_INTERVAL", "60")))
    args = parser.parse_args(argv)

    db = open_db(STATE_DIR / "sentinel.db")
    if args.once:
        stats = run_once(
            db=db,
            baseline=args.baseline,
            dry_run=args.dry_run,
        )
        print(json.dumps(stats, sort_keys=True))
        return 0 if stats["errors"] == 0 else 1

    log("T3 sentinel starting")
    while True:
        try:
            stats = run_once(db=db, baseline=args.baseline, dry_run=args.dry_run)
            if stats["notified"] or stats["errors"]:
                log(json.dumps(stats, sort_keys=True))
        except Exception as error:  # keep the sentinel alive
            log(f"sentinel cycle failed: {error}")
        time.sleep(max(15, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
