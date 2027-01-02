#!/usr/bin/env python3
"""One small scheduler for all deterministic proactive checks.

Keeping this in one process avoids five cron jobs, five interpreters, and
schedule drift. ZeroClaw's cron still owns user-created reminders and digests.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import aurora_check  # noqa: E402
import attention  # noqa: E402
import calendar_alerts  # noqa: E402
import calendar_sync  # noqa: E402
import completed_issues  # noqa: E402
import gcp_credits  # noqa: E402
import horizon_news  # noqa: E402
import schedule_store  # noqa: E402
import t3_sentinel  # noqa: E402
import watch_run  # noqa: E402
from assistant_common import STATE_DIR, atomic_write_json, log, utc_now  # noqa: E402

JOB_STATUS_FILE = "job-status.json"
PROACTIVE_ATTENTION_SOURCE = "proactive:jobs"

JOBS = [
    ("sentinel", 60),
    ("calendar_sync", 900),
    ("calendar_alerts", 300),
    ("aurora", 1800),
    ("watches", 900),
    ("gcp_credits", 3600),
    ("github_issues", 900),
    ("horizon_news", 300),
]


def run_job(name: str, *, dry_run: bool = False) -> dict:
    if name == "sentinel":
        db = t3_sentinel.open_db(STATE_DIR / "sentinel.db")
        try:
            return t3_sentinel.run_once(db=db, dry_run=dry_run)
        finally:
            db.close()
    if name == "calendar_sync":
        payload = calendar_sync.sync(7)
        if not dry_run:
            atomic_write_json(STATE_DIR / "calendar.json", payload)
        return {
            "events": len(payload.get("events", [])),
            "errors": len(payload.get("errors", [])),
        }
    if name == "calendar_alerts":
        return calendar_alerts.run_once(dry_run=dry_run)
    if name == "aurora":
        state = aurora_check.run_once(dry_run=dry_run)
        return {"alert": state.get("alert"), "reason": state.get("reason")}
    if name == "watches":
        return watch_run.run_once(dry_run=dry_run)
    if name == "gcp_credits":
        state = gcp_credits.run_once(dry_run=dry_run)
        return {
            "alert": state.get("alert"),
            "total_remaining": state.get("total_remaining"),
            "reason": state.get("reason"),
        }
    if name == "github_issues":
        state = completed_issues.run_once(dry_run=dry_run)
        return {
            "count": len(state.get("issues") or []),
            "login": state.get("login"),
        }
    if name == "horizon_news":
        state = horizon_news.run_once(dry_run=dry_run)
        return {
            "sent": bool(state.get("sent")),
            "date": state.get("date"),
            "items": state.get("items"),
            "reason": state.get("reason"),
        }
    raise ValueError(f"unknown job: {name}")


def load_job_status() -> dict:
    try:
        data = json.loads((STATE_DIR / JOB_STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    jobs = data.get("jobs") if isinstance(data, dict) else {}
    return jobs if isinstance(jobs, dict) else {}


def record_job_status(
    name: str,
    *,
    duration_ms: float,
    result=None,
    error: Exception | None = None,
) -> None:
    jobs = load_job_status()
    stamp = utc_now().isoformat()
    entry: dict = {
        "last_run": stamp,
        "ok": error is None,
        "duration_ms": int(round(duration_ms)),
    }
    if result is not None:
        entry["result"] = result
    if error is not None:
        entry["error"] = str(error)[:500]
    jobs[name] = entry
    try:
        atomic_write_json(
            STATE_DIR / JOB_STATUS_FILE,
            {"updated_at": stamp, "jobs": jobs},
        )
    except OSError as exc:
        log(f"cannot write job status for {name}: {exc}")
    if not name:
        return
    try:
        item_id = f"proactive-job-{name}"
        if error is None:
            attention.resolve_item(item_id, state_dir=STATE_DIR, now=stamp)
        else:
            attention.upsert_item(
                {
                    "id": item_id,
                    "category": "Quota / Health Warnings",
                    "title": f"Proactive job failed: {name}",
                    "detail": str(error)[:400],
                    "url": "",
                    "severity": "warning",
                    "source": PROACTIVE_ATTENTION_SOURCE,
                    "notify": False,
                },
                state_dir=STATE_DIR,
                now=stamp,
                ttl=24 * 3600,
            )
    except Exception as attention_error:
        log(f"cannot update job attention for {name}: {attention_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--job", choices=[name for name, _ in JOBS])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.job:
        print(json.dumps(run_job(args.job, dry_run=args.dry_run), sort_keys=True))
        return 0

    if args.once:
        results = {}
        for name, _ in JOBS:
            if not schedule_store.job_enabled(name):
                results[name] = {"skipped": "disabled"}
                continue
            started = time.monotonic()
            try:
                result = run_job(name, dry_run=args.dry_run)
                if not args.dry_run:
                    record_job_status(
                        name,
                        duration_ms=(time.monotonic() - started) * 1000,
                        result=result,
                    )
                results[name] = result
            except Exception as error:
                if not args.dry_run:
                    record_job_status(
                        name,
                        duration_ms=(time.monotonic() - started) * 1000,
                        error=error,
                    )
                log(f"job {name} failed: {error}")
                results[name] = {"error": str(error)}
        print(json.dumps(results, sort_keys=True))
        return 0

    intervals = dict(JOBS)
    next_run = {name: 0.0 for name, _ in JOBS}
    logged_disabled: set[str] = set()
    log("proactive daemon starting")
    while True:
        now = time.monotonic()
        for name, _ in JOBS:
            if not schedule_store.job_enabled(name):
                if name not in logged_disabled:
                    log(f"schedule disabled: {name}")
                    logged_disabled.add(name)
                next_run[name] = 0.0
                continue
            if name in logged_disabled:
                log(f"schedule enabled: {name}")
                logged_disabled.discard(name)
            if now < next_run[name]:
                continue
            started = time.monotonic()
            try:
                result = run_job(name)
                record_job_status(
                    name,
                    duration_ms=(time.monotonic() - started) * 1000,
                    result=result,
                )
                if result:
                    log(f"{name}: {json.dumps(result, sort_keys=True)}")
            except Exception as error:
                record_job_status(
                    name,
                    duration_ms=(time.monotonic() - started) * 1000,
                    error=error,
                )
                log(f"job {name} failed:\n{traceback.format_exc()}")
            next_run[name] = time.monotonic() + max(30, intervals[name])
        time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
