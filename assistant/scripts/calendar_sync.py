#!/usr/bin/env python3
"""Fetch read-only calendar ICS feeds into the assistant state directory."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    atomic_write_json,
    http_get,
    log,
    split_csv,
    utc_now,
)

DEFAULT_CONFIG = Path(
    os.environ.get("CALENDAR_CONFIG", "/etc/telegram-assistant/calendars.json")
)


def load_calendars(path: Path = DEFAULT_CONFIG) -> list[dict]:
    calendars: list[dict] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = []
    except (OSError, json.JSONDecodeError) as error:
        log(f"cannot read {path}: {error}")
        data = []
    if isinstance(data, dict):
        data = data.get("calendars", [])
    if isinstance(data, list):
        for index, item in enumerate(data):
            if isinstance(item, str):
                calendars.append({"name": f"Calendar {index + 1}", "url": item})
            elif isinstance(item, dict) and item.get("url"):
                calendars.append(
                    {"name": str(item.get("name") or f"Calendar {index + 1}"), "url": str(item["url"])}
                )
    for index, url in enumerate(split_csv(os.environ.get("CALENDAR_ICS_URLS", ""))):
        calendars.append({"name": f"Calendar {index + 1}", "url": url})
    return calendars


def _as_local(value) -> tuple[datetime, bool]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=TIMEZONE)
        return value.astimezone(TIMEZONE), False
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=TIMEZONE), True
    raise ValueError(f"unsupported date value: {value!r}")


def parse_calendar(text: str, calendar_name: str, start: datetime, end: datetime) -> list[dict]:
    try:
        import icalendar
        import recurring_ical_events
    except ImportError as error:
        raise RuntimeError(
            "calendar support requires icalendar and recurring-ical-events"
        ) from error

    calendar = icalendar.Calendar.from_ical(text)
    occurrences = recurring_ical_events.of(calendar).between(
        start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    )
    events: list[dict] = []
    for occurrence in occurrences:
        if str(occurrence.get("STATUS", "")).upper() == "CANCELLED":
            continue
        dtstart = occurrence.get("DTSTART")
        if dtstart is None:
            continue
        try:
            starts, all_day = _as_local(dtstart.dt)
        except ValueError:
            continue
        dtend = occurrence.get("DTEND")
        if dtend is not None:
            try:
                ends, _ = _as_local(dtend.dt)
            except ValueError:
                ends = starts + (timedelta(days=1) if all_day else timedelta(hours=1))
        else:
            ends = starts + (timedelta(days=1) if all_day else timedelta(hours=1))
        if ends <= starts:
            ends = starts + (timedelta(days=1) if all_day else timedelta(hours=1))
        if ends < start or starts > end:
            continue
        uid = str(occurrence.get("UID") or "")
        events.append(
            {
                "uid": f"{uid}|{starts.isoformat()}",
                "summary": str(occurrence.get("SUMMARY") or "Untitled event").strip(),
                "location": str(occurrence.get("LOCATION") or "").strip(),
                "calendar": calendar_name,
                "start": starts.isoformat(),
                "end": ends.isoformat(),
                "all_day": all_day,
            }
        )
    events.sort(key=lambda item: item["start"])
    return events


def sync(days: int = 7, calendars: list[dict] | None = None) -> dict:
    now = utc_now()
    start = now.astimezone(TIMEZONE) - timedelta(hours=1)
    end = start + timedelta(days=max(1, min(days, 31)))
    all_events: list[dict] = []
    errors: list[dict] = []
    for calendar in calendars if calendars is not None else load_calendars():
        try:
            text = http_get(calendar["url"], timeout=30)
            all_events.extend(parse_calendar(text, calendar["name"], start, end))
        except Exception as error:  # one bad feed must not hide the others
            log(f"calendar {calendar.get('name')} failed: {error}")
            errors.append({"calendar": calendar.get("name"), "error": str(error)[:300]})
    all_events.sort(key=lambda item: item["start"])
    return {
        "generated_at": now.isoformat(),
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "events": all_events[:1000],
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    payload = sync(args.days, load_calendars(args.config))
    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 1 if payload["errors"] and not payload["events"] else 0
    atomic_write_json(STATE_DIR / "calendar.json", payload)
    print(
        f"calendar sync: {len(payload['events'])} event(s), "
        f"{len(payload['errors'])} error(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
