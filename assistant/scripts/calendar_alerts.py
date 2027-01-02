#!/usr/bin/env python3
"""Send one timely Telegram alert for each upcoming calendar event."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    atomic_write_json,
    load_json,
    log,
    parse_datetime,
    utc_now,
)

CALENDAR_ATTENTION_SOURCE = "calendar"


def _read_events() -> list[dict]:
    data = load_json(STATE_DIR / "calendar.json", {})
    events = data.get("events", []) if isinstance(data, dict) else []
    return [event for event in events if isinstance(event, dict)]


def _clean_state(state: list[dict], now: datetime) -> list[dict]:
    cutoff = now - timedelta(days=7)
    kept = []
    for item in state:
        if not isinstance(item, dict):
            continue
        stamp = parse_datetime(item.get("alerted_at"))
        if stamp is None or stamp >= cutoff:
            kept.append(item)
    return kept


def run_once(
    *,
    notify_fn=None,
    now: datetime | None = None,
    window_minutes: int = 30,
    dry_run: bool = False,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=TIMEZONE)
    current = current.astimezone(TIMEZONE)
    state_path = STATE_DIR / "calendar-alerts.json"
    state = _clean_state(load_json(state_path, []), current)
    alerted = {str(item.get("key")) for item in state if isinstance(item, dict)}
    window = timedelta(minutes=max(1, window_minutes))
    sent = 0
    attention_items: list[dict] = []
    candidates: list[tuple[dict, str, datetime]] = []
    for event in _read_events():
        if event.get("all_day"):
            continue
        starts = parse_datetime(event.get("start"))
        if starts is None:
            continue
        starts = starts.astimezone(TIMEZONE)
        if starts < current - timedelta(minutes=5) or starts > current + window:
            continue
        key = f"{event.get('uid')}|{starts.isoformat()}"
        candidates.append((event, key, starts))
        minutes = max(0, round((starts - current).total_seconds() / 60))
        when = "now" if minutes == 0 else f"in {minutes} min"
        location = f" — {event['location']}" if event.get("location") else ""
        summary = str(event.get("summary") or "Untitled event")
        text = f"**Calendar {when}** — {summary} at `{starts:%H:%M}`{location}"
        detail = f"{when} at {starts:%H:%M}"
        if event.get("location"):
            detail += f" · {event['location']}"
        attention_items.append(
            {
                "id": "calendar-"
                + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
                "category": "Reminders / Calendar",
                "title": summary,
                "detail": detail,
                "url": "",
                "severity": "urgent",
                "source": CALENDAR_ATTENTION_SOURCE,
                "notify": True,
                "expires_at": (starts + timedelta(hours=1)).isoformat(),
            }
        )
    store_ok = True
    if not dry_run:
        try:
            attention.reconcile_source(
                CALENDAR_ATTENTION_SOURCE,
                attention_items,
                state_dir=STATE_DIR,
                now=current,
            )
        except Exception as error:
            log(f"calendar attention reconcile failed: {error}")
            store_ok = False
    for event, key, starts in candidates:
        if key in alerted:
            continue
        minutes = max(0, round((starts - current).total_seconds() / 60))
        when = "now" if minutes == 0 else f"in {minutes} min"
        location = f" — {event['location']}" if event.get("location") else ""
        summary = str(event.get("summary") or "Untitled event")
        text = f"**Calendar {when}** — {summary} at `{starts:%H:%M}`{location}"
        if dry_run:
            print(f"[dry-run calendar] {text}")
            ok = True
        elif notify_fn is not None:
            ok = notify_fn(text, priority="urgent")
        else:
            ok = store_ok
        if ok:
            sent += 1
            alerted.add(key)
            state.append({"key": key, "alerted_at": current.isoformat()})
    atomic_write_json(state_path, state)
    return {"sent": sent, "upcoming": len(_read_events())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--window-minutes", type=int, default=30)
    args = parser.parse_args(argv)
    result = run_once(window_minutes=args.window_minutes, dry_run=args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
