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
import calendar_alerts  # noqa: E402
import calendar_sync  # noqa: E402
import gcp_credits  # noqa: E402
import t3_sentinel  # noqa: E402
import watch_run  # noqa: E402
from assistant_common import STATE_DIR, atomic_write_json, log  # noqa: E402

JOBS = [
    ("sentinel", 60),
    ("calendar_sync", 900),
    ("calendar_alerts", 300),
    ("aurora", 1800),
    ("watches", 900),
    ("gcp_credits", 3600),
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
    raise ValueError(f"unknown job: {name}")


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
            try:
                results[name] = run_job(name, dry_run=args.dry_run)
            except Exception as error:
                log(f"job {name} failed: {error}")
                results[name] = {"error": str(error)}
        print(json.dumps(results, sort_keys=True))
        return 0

    intervals = dict(JOBS)
    next_run = {name: 0.0 for name, _ in JOBS}
    log("proactive daemon starting")
    while True:
        now = time.monotonic()
        for name, _ in JOBS:
            if now < next_run[name]:
                continue
            try:
                result = run_job(name)
                if result:
                    log(f"{name}: {json.dumps(result, sort_keys=True)}")
            except Exception:
                log(f"job {name} failed:\n{traceback.format_exc()}")
            next_run[name] = time.monotonic() + max(30, intervals[name])
        time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
