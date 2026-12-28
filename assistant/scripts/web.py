#!/usr/bin/env python3
"""Read-only web dashboard for the Telegram assistant."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import STATE_DIR, TIMEZONE, parse_datetime, utc_now  # noqa: E402
from gcp_credits import credit_label, format_money, short_date  # noqa: E402
import schedule_store  # noqa: E402

DEFAULT_BACKUPS_DIR = Path(
    os.environ.get("BACKUP_DIR", "/var/backups/telegram-assistant")
)
DEFAULT_CALENDARS_FILE = Path(
    os.environ.get("CALENDAR_CONFIG", "/etc/telegram-assistant/calendars.json")
)
DEFAULT_HORIZON_SUMMARY_DIR = Path(
    os.environ.get("HORIZON_SUMMARY_DIR", "/var/lib/horizon/summaries")
)
WEB_DIR = Path(__file__).resolve().parents[1] / "web"
DASHBOARD_CSS = WEB_DIR / "dashboard.css"
HORIZON_ASSETS = {
    "/news/assets/style.css": ("style.css", "text/css; charset=utf-8"),
    "/news/assets/horizon.css": ("horizon.css", "text/css; charset=utf-8"),
    "/news/assets/horizon-dark.css": ("horizon-dark.css", "text/css; charset=utf-8"),
    "/news/assets/horizon.js": ("horizon.js", "text/javascript; charset=utf-8"),
}
HORIZON_TAGLINE = "AI-curated daily digest of tech and research news"
HORIZON_FAVICON = (
    "data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 "
    "viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🌅</text></svg>"
)

JOBS = [
    {
        "id": "sentinel",
        "title": "T3 outbox",
        "interval_seconds": 60,
        "description": "Forwards alerts from the T3 outbox.",
    },
    {
        "id": "calendar_sync",
        "title": "Calendar sync",
        "interval_seconds": 900,
        "description": "Fetches the next seven days from the calendar feeds.",
    },
    {
        "id": "calendar_alerts",
        "title": "Calendar alerts",
        "interval_seconds": 300,
        "description": "Sends a reminder 30 minutes before timed events.",
    },
    {
        "id": "aurora",
        "title": "Aurora watch",
        "interval_seconds": 1800,
        "description": "Checks Kp, cloud cover, and darkness for Ålesund.",
    },
    {
        "id": "watches",
        "title": "Watches",
        "interval_seconds": 900,
        "description": "Runs the configured watches.",
    },
    {
        "id": "gcp_credits",
        "title": "GCP credits",
        "interval_seconds": 3600,
        "description": "Reads remaining Google Cloud trial credits.",
    },
    {
        "id": "github_issues",
        "title": "Completed issues",
        "interval_seconds": 900,
        "description": "Fetches recently completed GitHub issues.",
    },
    {
        "id": "horizon_news",
        "title": "Horizon news",
        "interval_seconds": 300,
        "description": "Sends the daily Horizon headline links and site link.",
    },
]


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _thread_notifications_enabled() -> bool:
    return os.environ.get("T3_THREAD_NOTIFICATIONS", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _calendar_names(path: Path) -> list[str]:
    data = _read_json(path, [])
    if isinstance(data, dict):
        data = data.get("calendars", [])
    names: list[str] = []
    if isinstance(data, list):
        for index, item in enumerate(data):
            if isinstance(item, dict):
                names.append(str(item.get("name") or f"Calendar {index + 1}"))
            elif isinstance(item, str):
                names.append(f"Calendar {index + 1}")
    return names


def _safe_watch(spec: dict) -> dict | None:
    spec_id = str(spec.get("id") or "").strip()
    if not spec_id:
        return None
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    extract = spec.get("extract") if isinstance(spec.get("extract"), dict) else {}
    raw_url = str(source.get("url") or "")
    parsed = urlparse(raw_url)
    if parsed.netloc:
        display_url = parsed.netloc + parsed.path
    else:
        display_url = raw_url
    if len(display_url) > 120:
        display_url = display_url[:117] + "…"
    condition = spec.get("condition") if isinstance(spec.get("condition"), dict) else {}
    value = condition.get("value")
    return {
        "id": spec_id,
        "enabled": spec.get("enabled") is not False,
        "runner": str(spec.get("runner") or "local"),
        "source_type": str(source.get("type") or extract.get("type") or "http"),
        "url": display_url,
        "condition": str(condition.get("operator") or "changed"),
        "condition_value": None if value is None else str(value)[:120],
        "cooldown_minutes": int(spec.get("cooldown_minutes") or 360),
        "schedule_minutes": int(spec.get("schedule_minutes") or 15),
    }


def _clean_gcp_credits(raw_credits) -> list[dict]:
    credits = []
    if not isinstance(raw_credits, list):
        return credits
    for credit in raw_credits:
        if not isinstance(credit, dict):
            continue
        credits.append(
            {
                "display_name": str(credit.get("display_name") or "Credit"),
                "remaining": credit.get("remaining"),
                "value": credit.get("value"),
                "currency": str(credit.get("currency") or ""),
                "end_time": credit.get("end_time"),
                "active": credit.get("active") is not False,
                "percent_remaining": credit.get("percent_remaining"),
            }
        )
    return credits


def _gcp_status(state_path: Path) -> dict:
    state = _read_json(state_path / "gcp-credits.json", {})
    if not isinstance(state, dict):
        state = {}
    history_raw = _read_json(state_path / "gcp-credits-history.json", [])
    if isinstance(history_raw, dict):
        history_raw = history_raw.get("samples", [])
    history = []
    history_by_currency: dict[str, list[dict]] = {}
    if isinstance(history_raw, list):
        for item in history_raw:
            if not isinstance(item, dict):
                continue
            stamp = parse_datetime(item.get("at"))
            if stamp is None:
                continue
            raw_totals = item.get("totals_by_currency")
            if isinstance(raw_totals, dict):
                for raw_currency, raw_value in raw_totals.items():
                    try:
                        total = float(raw_value)
                    except (TypeError, ValueError):
                        continue
                    currency_key = str(raw_currency or "")
                    history_by_currency.setdefault(currency_key, []).append(
                        {
                            "at": stamp.isoformat(),
                            "total": total,
                            "currency": currency_key,
                        }
                    )
                continue
            try:
                total = float(item.get("total"))
            except (TypeError, ValueError):
                continue
            entry = {
                "at": stamp.isoformat(),
                "total": total,
                "currency": str(item.get("currency") or ""),
            }
            history.append(entry)
            history_by_currency.setdefault(entry["currency"], []).append(entry)
    history.sort(key=lambda item: item["at"])
    for series in history_by_currency.values():
        series.sort(key=lambda item: item["at"])
    currency = str(state.get("currency") or "")
    credits = _clean_gcp_credits(state.get("credits"))
    default_console = str(
        state.get("console_url")
        or "https://console.cloud.google.com/billing/01B052-8966BC-5C53DA/credits?project=robust-helix-466315-c6"
    )
    accounts = []
    raw_accounts = state.get("accounts")
    if isinstance(raw_accounts, list):
        for index, account in enumerate(raw_accounts):
            if not isinstance(account, dict):
                continue
            account_currency = str(account.get("currency") or "")
            accounts.append(
                {
                    "id": str(account.get("id") or f"account-{index + 1}"),
                    "label": str(
                        account.get("label")
                        or account.get("id")
                        or f"Account {index + 1}"
                    ),
                    "billing_account": str(account.get("billing_account") or ""),
                    "project": str(account.get("project") or ""),
                    "checked_at": account.get("checked_at"),
                    "currency": account_currency,
                    "total_remaining": account.get("total_remaining"),
                    "credits": _clean_gcp_credits(account.get("credits")),
                    "console_url": str(account.get("console_url") or ""),
                    "error": str(account.get("error") or "") or None,
                }
            )
    if not accounts:
        accounts.append(
            {
                "id": "primary",
                "label": "Primary",
                "billing_account": "",
                "project": "",
                "checked_at": state.get("checked_at"),
                "currency": currency,
                "total_remaining": state.get("total_remaining"),
                "credits": credits,
                "console_url": default_console,
                "error": None,
            }
        )
    raw_totals = state.get("totals_by_currency")
    totals_by_currency: dict[str, float] = {}
    if isinstance(raw_totals, dict):
        for raw_currency, raw_value in raw_totals.items():
            try:
                totals_by_currency[str(raw_currency or "")] = float(raw_value)
            except (TypeError, ValueError):
                continue
    if not totals_by_currency:
        for account in accounts:
            if account.get("error") or account.get("total_remaining") is None:
                continue
            try:
                account_total = float(account["total_remaining"])
            except (TypeError, ValueError):
                continue
            account_currency = str(account.get("currency") or "")
            totals_by_currency[account_currency] = (
                totals_by_currency.get(account_currency, 0.0) + account_total
            )
    mixed_currency = bool(state.get("mixed_currency")) or len(totals_by_currency) > 1
    return {
        "checked_at": state.get("checked_at"),
        "total_remaining": state.get("total_remaining"),
        "currency": currency,
        "totals_by_currency": totals_by_currency,
        "mixed_currency": mixed_currency,
        "reason": str(state.get("reason") or ""),
        "errors": state.get("errors") if isinstance(state.get("errors"), list) else [],
        "threshold": state.get("threshold", 50.0),
        "cooldown_minutes": state.get("cooldown_minutes", 720),
        "report_hour": int(os.environ.get("GCP_CREDITS_REPORT_HOUR", "9")),
        "below_threshold": bool(state.get("below_threshold", False)),
        "credits": credits,
        "accounts": accounts,
        "history": history[-240:],
        "history_by_currency": {
            cur: series[-240:] for cur, series in history_by_currency.items()
        },
        "last_alert_at": state.get("last_alert_at"),
        "last_report_date": state.get("last_report_date"),
        "last_report_drain": state.get("last_report_drain"),
        "console_url": default_console,
    }


def _calendar_status(state_path: Path, calendars_file: Path, now: datetime) -> dict:
    configured = _calendar_names(calendars_file)
    state = _read_json(state_path / "calendar.json", {})
    if not isinstance(state, dict):
        state = {}
    raw_events = state.get("events") if isinstance(state.get("events"), list) else []
    events: list[dict] = []
    for event in raw_events:
        if not isinstance(event, dict):
            continue
        starts = parse_datetime(event.get("start"))
        ends = parse_datetime(event.get("end"))
        if ends is not None and ends < now:
            continue
        if starts is None:
            continue
        events.append(
            {
                "uid": str(event.get("uid") or ""),
                "summary": str(event.get("summary") or "Untitled event"),
                "location": str(event.get("location") or ""),
                "calendar": str(event.get("calendar") or ""),
                "start": starts.isoformat(),
                "end": (ends.isoformat() if ends else None),
                "all_day": bool(event.get("all_day")),
            }
        )
    events.sort(key=lambda item: item["start"])
    if not configured:
        configured = sorted({event["calendar"] for event in events if event["calendar"]})
    return {
        "configured": configured,
        "generated_at": state.get("generated_at"),
        "window_end": state.get("window_end"),
        "events": events[:60],
        "errors": state.get("errors") if isinstance(state.get("errors"), list) else [],
    }


def _aurora_status(state_path: Path) -> dict:
    state = _read_json(state_path / "aurora.json", {})
    if not isinstance(state, dict):
        state = {}
    return {
        "checked_at": state.get("checked_at"),
        "kp": state.get("kp"),
        "kp_time": state.get("kp_time"),
        "kp_forecast": state.get("kp_forecast"),
        "cloud": state.get("cloud"),
        "altitude": state.get("altitude"),
        "dark": state.get("dark"),
        "alert": bool(state.get("alert", False)),
        "reason": str(state.get("reason") or ""),
        "errors": state.get("errors") if isinstance(state.get("errors"), list) else [],
    }


def _t3_status(state_path: Path) -> dict:
    snapshot = _read_json(state_path / "t3.json", {})
    if not isinstance(snapshot, dict):
        snapshot = {}
    raw_threads = snapshot.get("threads") if isinstance(snapshot.get("threads"), list) else []
    threads = []
    for thread in raw_threads:
        if not isinstance(thread, dict):
            continue
        link = str(thread.get("link") or "")
        if not link.startswith(("http://", "https://")):
            link = ""
        threads.append(
            {
                "threadId": str(thread.get("threadId") or ""),
                "title": str(thread.get("title") or "Untitled thread"),
                "status": str(thread.get("status") or "unknown"),
                "updatedAt": thread.get("updatedAt") or thread.get("createdAt"),
                "link": link,
                "model": str(thread.get("model") or ""),
                "waitingForInput": bool(thread.get("waitingForInput", False)),
                "blocked": bool(thread.get("blockedOnThreadWait", False)),
            }
        )
    threads.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
    stats = snapshot.get("stats") if isinstance(snapshot.get("stats"), dict) else {}
    return {
        "thread_notifications": _thread_notifications_enabled(),
        "snapshot_updated_at": snapshot.get("updated_at"),
        "stats": stats,
        "threads": threads[:12],
        "thread_count": len(threads),
    }


def _completed_issues_status(state_path: Path) -> dict:
    state = _read_json(state_path / "completed-issues.json", {})
    if not isinstance(state, dict):
        state = {}
    raw_issues = state.get("issues") if isinstance(state.get("issues"), list) else []
    issues = []
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.startswith("https://github.com/"):
            continue
        title = " ".join(str(item.get("title") or "").split())
        if not title:
            continue
        closed_at = parse_datetime(item.get("closed_at"))
        if closed_at is None:
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            number = 0
        issues.append(
            {
                "number": number,
                "title": title,
                "url": url,
                "repository": str(item.get("repository") or "").strip(),
                "closed_at": closed_at.astimezone(timezone.utc).isoformat(),
            }
        )
    issues.sort(key=lambda item: item["closed_at"], reverse=True)
    try:
        window_days = int(state.get("window_days") or 30)
    except (TypeError, ValueError):
        window_days = 30
    try:
        total_count = int(state.get("total_count") or len(issues))
    except (TypeError, ValueError):
        total_count = len(issues)
    return {
        "checked_at": state.get("checked_at"),
        "login": str(state.get("login") or "givilamer2"),
        "window_days": max(1, window_days),
        "total_count": max(len(issues), total_count),
        "issues": issues,
    }


def _backup_status(backups_dir: Path) -> dict:
    try:
        files = sorted(
            (
                path
                for path in backups_dir.glob("assistant-*.tar.gz")
                if path.is_file()
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        files = []
    if not files:
        return {"latest": None, "filename": None, "size_bytes": None, "count": 0}
    latest = files[0]
    try:
        stamp = datetime.fromtimestamp(
            latest.stat().st_mtime, tz=timezone.utc
        ).isoformat()
        size = latest.stat().st_size
    except OSError:
        stamp = None
        size = None
    return {
        "latest": stamp,
        "filename": latest.name,
        "size_bytes": size,
        "count": len(files),
    }


def _job_summary(
    job_id: str,
    entry: dict,
    *,
    thread_notifications: bool,
    status: dict,
) -> tuple[str, bool]:
    error = str(entry.get("error") or "").strip()
    if error:
        return error, False
    result = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    if job_id == "sentinel":
        errors = int(result.get("errors") or 0)
        notified = int(result.get("notified") or 0)
        if thread_notifications:
            parts = [f"{int(result.get('seen') or 0)} threads checked"]
        else:
            parts = ["Outbox checked"]
        if notified:
            parts.append(f"{notified} sent")
        parts.append(f"{errors} errors" if errors else "No errors")
        return " · ".join(parts), errors == 0
    if job_id == "calendar_sync":
        events = int(result.get("events") or 0)
        errors = int(result.get("errors") or 0)
        return (
            f"{events} upcoming · {errors} feed errors"
            if errors
            else f"{events} upcoming · No feed errors",
            errors == 0,
        )
    if job_id == "calendar_alerts":
        sent = int(result.get("sent") or 0)
        upcoming = int(result.get("upcoming") or 0)
        return f"{sent} reminders sent · {upcoming} upcoming events", True
    if job_id == "aurora":
        if result.get("alert"):
            return "Aurora alert sent", True
        reason = str(result.get("reason") or "Checked").strip()
        aurora = status.get("aurora", {})
        errors = aurora.get("errors") if isinstance(aurora, dict) else []
        if errors:
            return f"{reason} · {len(errors)} data errors", False
        return reason or "Checked", True
    if job_id == "watches":
        specs = int(result.get("specs") or 0)
        errors = int(result.get("errors") or 0)
        if specs == 0:
            return "No enabled watches", errors == 0
        items = int(result.get("items") or 0)
        sent = int(result.get("sent") or 0)
        parts = [f"{specs} active", f"{items} items checked"]
        if sent:
            parts.append(f"{sent} sent")
        parts.append(f"{errors} errors" if errors else "No errors")
        return " · ".join(parts), errors == 0
    if job_id == "gcp_credits":
        gcp = status.get("gcp_credits", {})
        errors = gcp.get("errors") if isinstance(gcp, dict) else []
        if errors or result.get("reason") == "credit check failed":
            detail = errors[0] if errors else "credit check failed"
            return f"Credit check failed: {detail}", False
        total = result.get("total_remaining")
        if isinstance(gcp, dict) and gcp.get("mixed_currency"):
            total = None
        if total is None:
            total = gcp.get("total_remaining") if isinstance(gcp, dict) else None
        accounts = gcp.get("accounts") if isinstance(gcp, dict) else []
        if total is None:
            parts = []
            if isinstance(accounts, list):
                for account in accounts:
                    if not isinstance(account, dict) or account.get("total_remaining") is None:
                        continue
                    parts.append(
                        format_money(
                            float(account["total_remaining"]),
                            str(account.get("currency") or ""),
                        )
                    )
            if parts:
                return f" + ".join(parts) + " remaining", True
            return "No balance recorded yet", True
        currency = gcp.get("currency", "") if isinstance(gcp, dict) else ""
        suffix = f" · {len(accounts)} accounts" if isinstance(accounts, list) and len(accounts) > 1 else ""
        return f"{format_money(float(total), currency)} remaining{suffix}", True
    if job_id == "github_issues":
        completed = status.get("completed_issues", {})
        issues = completed.get("issues") if isinstance(completed, dict) else []
        count = len(issues) if isinstance(issues, list) else 0
        login = completed.get("login", "") if isinstance(completed, dict) else ""
        suffix = f" for {login}" if login else ""
        return f"{count} completed recently{suffix}", True
    if job_id == "horizon_news":
        if result.get("sent"):
            return f"Sent {int(result.get('items') or 0)} headlines · {result.get('date') or 'today'}", True
        reason = str(result.get("reason") or "").strip()
        if reason == "already sent":
            return f"Already sent {result.get('date') or 'today'}", True
        if reason in {"stale", "no digest"} or not reason:
            return "No new briefing", True
        return reason, True
    return "Checked", True


def collect_status(
    *,
    state_dir: Path | None = None,
    calendars_file: Path | None = None,
    backups_dir: Path | None = None,
    now: datetime | None = None,
) -> dict:
    state_path = Path(state_dir or STATE_DIR)
    calendars_path = Path(calendars_file or DEFAULT_CALENDARS_FILE)
    backups_path = Path(backups_dir or DEFAULT_BACKUPS_DIR)
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    thread_notifications = _thread_notifications_enabled()

    gcp = _gcp_status(state_path)
    calendar = _calendar_status(state_path, calendars_path, current)
    aurora = _aurora_status(state_path)
    t3 = _t3_status(state_path)
    completed_issues = _completed_issues_status(state_path)
    backup = _backup_status(backups_path)

    watches_raw = _read_json(state_path / "watches.json", [])
    if isinstance(watches_raw, dict):
        watches_raw = watches_raw.get("watches", [])
    watch_specs = []
    if isinstance(watches_raw, list):
        for spec in watches_raw:
            if isinstance(spec, dict):
                view = _safe_watch(spec)
                if view:
                    watch_specs.append(view)

    job_status_raw = _read_json(state_path / "job-status.json", {})
    jobs_raw = (
        job_status_raw.get("jobs")
        if isinstance(job_status_raw, dict)
        else {}
    )
    if not isinstance(jobs_raw, dict):
        jobs_raw = {}

    status: dict = {
        "generated_at": current.isoformat(),
        "timezone": str(TIMEZONE),
        "gcp_credits": gcp,
        "calendar": calendar,
        "watches": {"specs": watch_specs},
        "aurora": aurora,
        "t3": t3,
        "completed_issues": completed_issues,
        "backup": backup,
    }

    fallbacks = {
        "sentinel": None,
        "calendar_sync": calendar.get("generated_at"),
        "calendar_alerts": None,
        "aurora": aurora.get("checked_at"),
        "watches": None,
        "gcp_credits": gcp.get("checked_at"),
        "github_issues": completed_issues.get("checked_at"),
        "horizon_news": None,
    }
    schedule = schedule_store.load_schedule(state_path)
    jobs = []
    for meta in JOBS:
        entry = jobs_raw.get(meta["id"])
        entry = entry if isinstance(entry, dict) else {}
        summary, ok = _job_summary(
            meta["id"],
            entry,
            thread_notifications=thread_notifications,
            status=status,
        )
        if entry.get("ok") is False:
            ok = False
        schedule_entry = schedule.get("jobs", {}).get(meta["id"], {})
        enabled = schedule_entry.get("enabled", True) is not False
        jobs.append(
            {
                "id": meta["id"],
                "title": meta["title"],
                "description": meta["description"],
                "interval_seconds": meta["interval_seconds"],
                "enabled": enabled,
                "last_run": entry.get("last_run") or fallbacks.get(meta["id"]),
                "duration_ms": entry.get("duration_ms"),
                "ok": ok if (entry or fallbacks.get(meta["id"])) else None,
                "summary": summary if (entry or fallbacks.get(meta["id"])) else "Not run yet",
            }
        )
    status["jobs"] = jobs
    return status


def _e(value) -> str:
    return html.escape(str(value), quote=True)


def _interval_label(seconds: int) -> str:
    if seconds == 60:
        return "Every minute"
    if seconds == 3600:
        return "Every hour"
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"Every {minutes} minutes"
    return f"Every {seconds} seconds"


def _relative(value, now: datetime) -> str:
    stamp = parse_datetime(value) if not isinstance(value, datetime) else value
    if stamp is None:
        return ""
    diff = (now - stamp.astimezone(timezone.utc)).total_seconds()
    future = diff < 0
    amount = abs(diff)
    if amount < 45:
        return "just now"
    if amount < 3600:
        text = f"{max(1, round(amount / 60))} min"
    elif amount < 86400:
        text = f"{round(amount / 3600)} h"
    else:
        text = f"{round(amount / 86400)} d"
    return f"in {text}" if future else f"{text} ago"


def _time_element(value, now: datetime, *, include_relative: bool = True) -> str:
    stamp = parse_datetime(value) if not isinstance(value, datetime) else value
    if stamp is None:
        return '<span class="muted">—</span>'
    local = stamp.astimezone(TIMEZONE)
    if local.year == now.astimezone(TIMEZONE).year:
        absolute = local.strftime("%d %b, %H:%M")
    else:
        absolute = local.strftime("%d %b %Y, %H:%M")
    title = local.strftime("%A %d %B %Y, %H:%M %Z")
    rel = (
        f' <span class="rel">· {_e(_relative(stamp, now))}</span>'
        if include_relative
        else ""
    )
    return f'<time datetime="{_e(stamp.isoformat())}" title="{_e(title)}">{_e(absolute)}{rel}</time>'


def _event_when(event: dict) -> tuple[str, str]:
    starts = parse_datetime(event.get("start"))
    ends = parse_datetime(event.get("end"))
    if starts is None:
        return "—", ""
    start_local = starts.astimezone(TIMEZONE)
    end_local = ends.astimezone(TIMEZONE) if ends else None
    if event.get("all_day"):
        date_text = start_local.strftime("%a %d %b")
        if end_local and end_local.date() > start_local.date():
            # All-day end is commonly exclusive; show the last covered day.
            last_day = end_local.date()
            if end_local.hour == 0 and end_local.minute == 0:
                from datetime import timedelta

                last_day = (end_local - timedelta(days=1)).date()
            if last_day > start_local.date():
                date_text += " – " + last_day.strftime("%a %d %b")
        return date_text, "All day"
    date_text = start_local.strftime("%a %d %b")
    if end_local:
        if end_local.date() == start_local.date():
            time_text = f"{start_local:%H:%M}–{end_local:%H:%M}"
        else:
            time_text = f"{start_local:%H:%M} – {end_local:%d %b %H:%M}"
    else:
        time_text = start_local.strftime("%H:%M")
    return date_text, time_text


def _render_history(history: list[dict], currency: str, now: datetime) -> str:
    if len(history) < 2:
        return '<p class="note">Not enough balance history yet.</p>'
    values = [float(item["total"]) for item in history]
    minimum, maximum = min(values), max(values)
    span = maximum - minimum or 1.0
    width, height = 640.0, 96.0
    pad_x, pad_y = 6.0, 12.0
    count = len(values)
    points = []
    for index, value in enumerate(values):
        x = pad_x + (width - 2 * pad_x) * (index / (count - 1))
        y = pad_y + (height - 2 * pad_y) * (1 - (value - minimum) / span)
        points.append((x, y))
    path = " ".join(
        f"{'M' if index == 0 else 'L'}{x:.2f} {y:.2f}"
        for index, (x, y) in enumerate(points)
    )
    last_x, last_y = points[-1]
    first_stamp = parse_datetime(history[0]["at"])
    last_stamp = parse_datetime(history[-1]["at"])
    first_label = (
        first_stamp.astimezone(TIMEZONE).strftime("%d %b, %H:%M")
        if first_stamp
        else ""
    )
    last_label = (
        last_stamp.astimezone(TIMEZONE).strftime("%d %b, %H:%M")
        if last_stamp
        else ""
    )
    svg = f'''<svg viewBox="0 0 {width:.0f} {height:.0f}" role="img" aria-label="Credit balance history">
  <path d="{path}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
  <circle cx="{last_x:.2f}" cy="{last_y:.2f}" r="3.5" fill="currentColor"/>
</svg>'''
    return f'''<figure class="chart">
  {svg}
  <figcaption class="chart-meta">
    <span>{_e(first_label)} · {_e(format_money(values[0], currency))}</span>
    <span>{_e(last_label)} · {_e(format_money(values[-1], currency))}</span>
  </figcaption>
</figure>'''


def _render_credit_list(credits: list[dict], default_currency: str) -> str:
    rows = []
    for credit in credits:
        if credit.get("active") is False:
            continue
        remaining = credit.get("remaining")
        value = credit.get("value")
        currency = credit.get("currency") or default_currency
        if remaining is None:
            continue
        label = credit_label({"display_name": credit.get("display_name")})
        percent = credit.get("percent_remaining")
        try:
            bar_width = max(0.0, min(100.0, float(percent)))
        except (TypeError, ValueError):
            bar_width = 0.0
        expiry = short_date(credit.get("end_time")) if credit.get("end_time") else ""
        meta_parts = []
        if value:
            meta_parts.append(
                f"of {format_money(float(value), currency)} original"
            )
        if expiry:
            meta_parts.append(f"expires {expiry}")
        rows.append(
            f'''<div class="credit">
  <div class="credit-head"><span class="credit-name">{_e(label)}</span><span class="credit-money">{_e(format_money(float(remaining), currency))}</span></div>
  <div class="bar" aria-hidden="true"><span style="width: {bar_width:.1f}%"></span></div>
  <div class="credit-meta">{_e(" · ".join(meta_parts))}</div>
</div>'''
        )
    if not rows:
        return '<p class="empty">No active credits recorded.</p>'
    return '<div class="credit-list">' + "".join(rows) + '</div>'


HORIZON_DIGEST_RE = re.compile(r"^horizon-(\d{4}-\d{2}-\d{2})-([a-z]{2})\.md$")
HORIZON_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _horizon_digests(summary_dir: Path | str | None = None) -> list[tuple[str, Path]]:
    root = Path(summary_dir or DEFAULT_HORIZON_SUMMARY_DIR)
    by_date: dict[str, tuple[str, Path]] = {}
    try:
        paths = list(root.glob("horizon-*.md"))
    except OSError:
        return []
    for path in paths:
        match = HORIZON_DIGEST_RE.match(path.name)
        if not match:
            continue
        date, language = match.groups()
        current = by_date.get(date)
        if current is None or (language == "en" and current[0] != "en"):
            by_date[date] = (language, path)
    return sorted(
        ((date, item[1]) for date, item in by_date.items()),
        key=lambda item: item[0],
        reverse=True,
    )


def _normalize_horizon_markdown(markdown_text: str) -> str:
    """Ensure lists start on a new block, matching upstream kramdown output."""
    list_marker = re.compile(r"^(?: {0,3})(?:\d+[.)]|[-*+])\s+")
    normalized: list[str] = []
    in_fence = False
    for line in markdown_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        if not in_fence and list_marker.match(line):
            previous = normalized[-1] if normalized else ""
            if previous.strip() and not list_marker.match(previous):
                normalized.append("")
        normalized.append(line)
    result = "\n".join(normalized)
    if markdown_text.endswith("\n"):
        result += "\n"
    return result


def _render_horizon_markdown(markdown_text: str) -> str:
    import markdown

    text = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1>",
        "",
        markdown_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"^# .*\n", "", text, count=1)
    text = _normalize_horizon_markdown(text)
    return markdown.markdown(text, extensions=["extra", "sane_lists", "toc"])


def _horizon_description(markdown_text: str) -> str:
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            description = stripped.lstrip(">").strip()
            if description:
                return description
    return HORIZON_TAGLINE


def _horizon_page(
    *,
    title: str,
    heading: str,
    body: str,
    description: str = HORIZON_TAGLINE,
) -> str:
    return f'''<!DOCTYPE html>
<html lang="en-US">
  <head>
    <meta charset="UTF-8">
    <title>{_e(title)}</title>
    <meta name="description" content="{_e(description)}">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="theme-color" content="#1a1726">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <link rel="preconnect" href="https://fonts.gstatic.com">
    <link rel="preload" href="https://fonts.googleapis.com/css?family=Open+Sans:400,700&amp;display=swap" as="style" type="text/css" crossorigin>
    <link rel="stylesheet" href="/news/assets/style.css">
    <link rel="icon" href="{HORIZON_FAVICON}">
    <link rel="apple-touch-icon" href="{HORIZON_FAVICON}">
    <link rel="shortcut icon" href="{HORIZON_FAVICON}">
    <link rel="stylesheet" href="/news/assets/horizon.css">
    <link rel="stylesheet" href="/news/assets/horizon-dark.css">
    <style>
.rss-icon{{opacity:.6;color:inherit;margin-inline-start:12px;vertical-align:middle;text-decoration:none;transition:all .2s}}
.rss-icon:hover{{opacity:1;color:#f26522}}
.rss-icon svg{{width:0.9em;height:0.9em;display:inline-block}}
</style>
    <script src="/news/assets/horizon.js" defer></script>
  </head>
  <body>
    <a id="skip-to-content" href="#content">Skip to the content.</a>

    <header class="page-header" role="banner">
      <h1 class="project-name">{_e(heading)}</h1>
      <h2 class="project-tagline">{_e(HORIZON_TAGLINE)}</h2>
      <a href="https://github.com/Thysrael/Horizon" class="btn">View on GitHub</a>
    </header>

    <main id="content" class="main-content" role="main">
{body}
      <footer class="site-footer">
        <span class="site-footer-owner"><a href="https://github.com/Thysrael/Horizon">Horizon</a> is maintained by <a href="https://github.com/Thysrael">Thysrael</a>.</span>
        <span class="site-footer-credits">This page was generated by <a href="https://pages.github.com">GitHub Pages</a>. · <a href="/news/archive">All briefings</a></span>
      </footer>
    </main>
  </body>
</html>'''


def render_horizon_news(
    summary_dir: Path | str | None = None,
    date: str | None = None,
) -> str:
    digests = _horizon_digests(summary_dir)
    by_date = dict(digests)
    selected_date = date or (digests[0][0] if digests else None)
    path = by_date.get(selected_date) if selected_date else None
    source = ""
    if path is not None:
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            source = ""
    if source:
        body = _render_horizon_markdown(source)
        description = _horizon_description(source)
    else:
        body = (
            '<p class="empty">Briefing is empty.</p>'
            if path is not None
            else (
                '<p class="empty">No briefings yet.</p>'
                if date is None
                else '<p class="empty">Briefing not found.</p>'
            )
        )
        description = HORIZON_TAGLINE
    if selected_date:
        heading = f"Horizon Summary: {selected_date} (EN)"
        title = f"{heading} | Horizon Daily"
    else:
        heading = "Horizon Daily"
        title = "Horizon Daily"
    return _horizon_page(
        title=title,
        heading=heading,
        body=body,
        description=description,
    )


def render_horizon_archive(summary_dir: Path | str | None = None) -> str:
    digests = _horizon_digests(summary_dir)
    rows = "\n".join(
        f'  <li><a href="/news/{_e(digest_date)}">{_e(digest_date)}</a></li>'
        for digest_date, _ in digests[:60]
    )
    if digests:
        body = (
            '<h1 id="daily-digest">Daily Digest</h1>\n\n'
            '<p>English summaries generated by '
            '<a href="https://github.com/Thysrael/Horizon">Horizon</a>.</p>\n\n'
            f'<ul>\n{rows}\n</ul>'
        )
    else:
        body = (
            '<h1 id="daily-digest">Daily Digest</h1>\n\n'
            '<p class="empty">No briefings yet.</p>'
        )
    return _horizon_page(
        title="Daily Digest | Horizon Daily",
        heading="Horizon Daily",
        body=body,
    )


def render_dashboard(status: dict) -> str:
    now = parse_datetime(status.get("generated_at")) or utc_now()
    now_local = now.astimezone(TIMEZONE)
    gcp = status["gcp_credits"]
    calendar = status["calendar"]
    watches = status["watches"]["specs"]
    aurora = status["aurora"]
    t3 = status["t3"]
    completed = status.get("completed_issues") or {}
    backup = status["backup"]
    jobs = status["jobs"]

    job_rows = []
    for job in jobs:
        if job["summary"].startswith("Not run yet"):
            last = '<span class="muted">Not run yet</span>'
        else:
            last = _time_element(job["last_run"], now)
        result_class = " error" if job["ok"] is False else ""
        enabled = job.get("enabled", True) is not False
        disabled_badge = "" if enabled else '<span class="job-state">Disabled</span>'
        row_class = "job" if enabled else "job is-disabled"
        job_rows.append(
            f'''<li class="{row_class}">
  <div class="job-head"><span class="job-name">{_e(job["title"])}{disabled_badge}</span><span class="job-interval">{_e(_interval_label(job["interval_seconds"]))}</span></div>
  <p class="job-result{result_class}">{_e(job["summary"])}</p>
  <p class="job-time">{last}</p>
</li>'''
        )
    enabled_jobs = sum(1 for job in jobs if job.get("enabled", True) is not False)

    gcp_total = gcp.get("total_remaining")
    gcp_currency = gcp.get("currency") or ""
    gcp_accounts = gcp.get("accounts") or []
    multi_account = len(gcp_accounts) > 1
    totals_by_currency = gcp.get("totals_by_currency") or {}
    mixed_currency = bool(gcp.get("mixed_currency")) or len(totals_by_currency) > 1
    if gcp_total is not None:
        gcp_money = format_money(float(gcp_total), gcp_currency)
        gcp_amount, gcp_unit = gcp_money.rsplit(" ", 1) if gcp_currency.upper() not in {"", "USD"} and gcp_money.endswith(gcp_currency.upper()) else (gcp_money, "")
    elif multi_account and mixed_currency:
        gcp_amount, gcp_unit = f"{len(gcp_accounts)} accounts", ""
    else:
        gcp_amount, gcp_unit = "Unavailable", ""
    if mixed_currency:
        gcp_caption = (
            "Balances are shown per account in each billing currency. "
            f"Alerts trigger when any account falls below {gcp.get('threshold', 50.0):g} "
            "in its own currency. "
            f"Reminders repeat at most every {int(gcp.get('cooldown_minutes', 720)) // 60} hours. "
            f"Daily report at {int(gcp.get('report_hour', 9)):02d}:00 Oslo."
        )
    else:
        gcp_caption = (
            (f"Combined across {len(gcp_accounts)} accounts. " if multi_account else "")
            + f"Alerts below {format_money(float(gcp.get('threshold', 50.0)), gcp_currency)}. "
            f"Reminders repeat at most every {int(gcp.get('cooldown_minutes', 720)) // 60} hours. "
            f"Daily report at {int(gcp.get('report_hour', 9)):02d}:00 Oslo."
        )
    gcp_errors = gcp.get("errors") or []
    error_block = ""
    if gcp_errors:
        error_block = (
            '<p class="error-text">Credit check failed: '
            + _e("; ".join(str(item) for item in gcp_errors[:2]))
            + "</p>"
        )
    if multi_account:
        account_blocks = []
        for account in gcp_accounts:
            account_currency = account.get("currency") or gcp_currency
            account_total = account.get("total_remaining")
            if account_total is not None:
                account_money = format_money(float(account_total), account_currency)
                if (
                    account_currency.upper() not in {"", "USD"}
                    and account_money.endswith(account_currency.upper())
                ):
                    account_amount, account_unit = account_money.rsplit(" ", 1)
                else:
                    account_amount, account_unit = account_money, ""
            else:
                account_amount, account_unit = "Unavailable", ""
            account_error = account.get("error")
            account_error_html = (
                f'<p class="error-text">{_e(account_error)}</p>'
                if account_error
                else ""
            )
            account_link = ""
            if str(account.get("console_url") or "").startswith("https://"):
                account_link = (
                    f'<p class="note"><a href="{_e(account.get("console_url"))}" '
                    'rel="noopener noreferrer">Open billing credits</a></p>'
                )
            billing_note = account.get("billing_account") or ""
            account_blocks.append(
                f'''<div class="gcp-account">
  <div class="gcp-account-head"><h3>{_e(account.get("label"))}</h3><span class="section-note">{_e(billing_note)}</span></div>
  <div class="balance"><span class="amount">{_e(account_amount)}</span><span class="currency">{_e(account_unit)}</span></div>
  {account_error_html}
  {_render_credit_list(account.get("credits") or [], account_currency)}
  {account_link}
</div>'''
            )
        gcp_body_html = '<div class="gcp-accounts">' + "".join(account_blocks) + "</div>"
    else:
        gcp_body_html = _render_credit_list(gcp.get("credits", []), gcp_currency)
    history = gcp.get("history") or []
    history_by_currency = gcp.get("history_by_currency") or {}
    if mixed_currency and history_by_currency:
        charts = []
        for chart_currency in sorted(history_by_currency):
            series = history_by_currency.get(chart_currency) or []
            if len(series) < 2:
                continue
            label = chart_currency or "Credits"
            charts.append(
                f'<p class="note">{_e(label)} balance history</p>'
                + _render_history(series, chart_currency, now)
            )
        chart_html = "".join(charts) if charts else '<p class="note">Not enough balance history yet.</p>'
    else:
        chart_html = _render_history(history, gcp_currency, now)
    gcp_checked = _time_element(gcp.get("checked_at"), now)
    gcp_alert_note = ""
    if gcp.get("last_alert_at"):
        gcp_alert_note = (
            f'<p class="note">Last low-credit alert {_e(_relative(gcp.get("last_alert_at"), now))}'
            f' ({_time_element(gcp.get("last_alert_at"), now, include_relative=False)}).</p>'
        )
    if gcp.get("last_report_date"):
        drain = gcp.get("last_report_drain")
        drain_text = ""
        if drain is not None:
            drain_text = f" · previous day drain {format_money(float(drain), gcp_currency)}"
        gcp_alert_note += (
            f'<p class="note">Last daily report {_e(gcp.get("last_report_date"))}{_e(drain_text)}.</p>'
        )
    console_link = ""
    if str(gcp.get("console_url") or "").startswith("https://"):
        console_link = (
            f'<a href="{_e(gcp.get("console_url"))}" rel="noopener noreferrer">Open billing credits</a>'
        )
    gcp_links_html = "" if multi_account else f'<p class="note">{console_link}</p>'

    calendar_events = calendar.get("events", [])
    if calendar_events:
        event_rows = []
        for event in calendar_events:
            date_text, time_text = _event_when(event)
            details = [part for part in (event.get("calendar"), event.get("location")) if part]
            meta = " · ".join(details)
            event_rows.append(
                f'''<li class="event">
  <div class="event-when"><span>{_e(date_text)}</span><span class="event-time">{_e(time_text)}</span></div>
  <div class="event-body"><p class="event-title">{_e(event.get("summary"))}</p><p class="event-meta">{_e(meta)}</p></div>
</li>'''
            )
        calendar_body = '<ul class="event-list">' + "".join(event_rows) + "</ul>"
    else:
        calendar_body = '<p class="empty">No upcoming events in the next 7 days.</p>'
    calendar_errors = calendar.get("errors") or []
    if calendar_errors:
        calendar_body += (
            '<p class="error-text">Feed errors: '
            + _e("; ".join(str(item.get("calendar") or "calendar") + ": " + str(item.get("error") or "") for item in calendar_errors[:3]))
            + "</p>"
        )
    calendar_feeds = calendar.get("configured") or []
    feed_note = (
        f'<p class="note">Feeds: {_e(", ".join(calendar_feeds))}. Synced {_time_element(calendar.get("generated_at"), now)}.</p>'
        if calendar_feeds
        else f'<p class="note">Synced {_time_element(calendar.get("generated_at"), now)}.</p>'
    )

    if watches:
        watch_rows = []
        for spec in watches:
            state_text = "Enabled" if spec["enabled"] else "Disabled"
            condition = spec["condition"]
            if spec.get("condition_value") not in (None, ""):
                condition += f" {spec['condition_value']}"
            watch_rows.append(
                f'''<li class="watch">
  <div class="watch-head"><span class="watch-name">{_e(spec["id"])}</span><span class="watch-state">{_e(state_text)} · {_e(spec["source_type"])}</span></div>
  <p class="watch-detail">{_e(spec.get("url") or "No source URL")}</p>
  <p class="note">Match {_e(condition)} · cooldown {_e(spec["cooldown_minutes"])} min</p>
</li>'''
            )
        watches_body = '<ul class="watch-list">' + "".join(watch_rows) + "</ul>"
    else:
        watches_body = '<p class="empty">No watches configured.</p>'
    watches_job = next((job for job in jobs if job["id"] == "watches"), None)
    if watches_job and watches_job["summary"] != "Not run yet":
        watches_body += (
            f'<p class="note">Last run {_time_element(watches_job["last_run"], now)} — {_e(watches_job["summary"])}.</p>'
        )

    aurora_errors = aurora.get("errors") or []
    aurora_kp = aurora.get("kp")
    aurora_forecast = aurora.get("kp_forecast")
    aurora_cloud = aurora.get("cloud")
    aurora_dark = aurora.get("dark")
    if aurora_kp is None and aurora.get("checked_at") is None:
        aurora_body = '<p class="empty">No aurora check yet.</p>'
    else:
        aurora_body = f'''<dl class="kv">
  <div><dt>Kp now</dt><dd>{_e("—" if aurora_kp is None else f"{float(aurora_kp):.1f}")}</dd></div>
  <div><dt>Forecast max (12 h)</dt><dd>{_e("—" if aurora_forecast is None else f"{float(aurora_forecast):.1f}")}</dd></div>
  <div><dt>Cloud cover</dt><dd>{_e("—" if aurora_cloud is None else f"{float(aurora_cloud):.0f}%")}</dd></div>
  <div><dt>Dark at location</dt><dd>{_e("—" if aurora_dark is None else ("Yes" if aurora_dark else "No"))}</dd></div>
</dl>
<p class="note">{_e(aurora.get("reason") or "Checked")}. Checked {_time_element(aurora.get("checked_at"), now)}.</p>'''
        if aurora.get("alert"):
            aurora_body += '<p class="warning-text">Alert condition met on the last check.</p>'
        if aurora_errors:
            aurora_body += (
                '<p class="error-text">Data errors: '
                + _e("; ".join(str(item) for item in aurora_errors[:2]))
                + "</p>"
            )

    thread_notifications = bool(t3.get("thread_notifications"))
    t3_note = (
        "Thread updates are on."
        if thread_notifications
        else "Thread updates are off; the bot only forwards T3 outbox alerts."
    )
    t3_threads = t3.get("threads") or []
    if t3_threads:
        thread_rows = []
        for thread in t3_threads:
            link = (
                f' <a href="{_e(thread["link"])}" rel="noopener noreferrer">Open in T3</a>'
                if thread.get("link")
                else ""
            )
            status_text = str(thread.get("status") or "unknown").replace("_", " ")
            thread_rows.append(
                f'''<li class="thread">
  <div class="thread-head"><span class="thread-title">{_e(thread.get("title"))}</span><span class="thread-status status-{_e(str(thread.get("status") or "unknown"))}">{_e(status_text)}</span></div>
  <p class="thread-meta">{_time_element(thread.get("updatedAt"), now)}{link}</p>
</li>'''
            )
        count_note = ""
        total = int(t3.get("thread_count") or len(t3_threads))
        if total > len(t3_threads):
            count_note = f" Showing {len(t3_threads)} of {total} recent threads."
        t3_body = (
            f'<p class="note">Snapshot saved {_time_element(t3.get("snapshot_updated_at"), now)}.{_e(count_note)}</p>'
            '<ul class="thread-list">'
            + "".join(thread_rows)
            + "</ul>"
        )
    else:
        t3_body = '<p class="empty">No T3 thread snapshot saved yet.</p>'

    completed_list = completed.get("issues") or []
    if completed_list:
        completed_rows = []
        for issue in completed_list:
            repo = str(issue.get("repository") or "")
            number = issue.get("number") or 0
            reference = f"{repo}#{number}" if repo and number else ""
            ref_html = (
                f'<span class="issue-repo">{_e(reference)}</span> · '
                if reference
                else ""
            )
            completed_rows.append(
                f'''<li class="issue">
  <div class="issue-head"><a href="{_e(issue.get("url"))}" rel="noopener noreferrer">{_e(issue.get("title"))}</a></div>
  <p class="issue-meta">{ref_html}Completed {_time_element(issue.get("closed_at"), now)}</p>
</li>'''
            )
        completed_body = (
            '<ul class="issue-list">' + "".join(completed_rows) + "</ul>"
        )
    else:
        completed_body = '<p class="empty">No recently completed issues.</p>'
    completed_login = completed.get("login") or "givilamer2"
    completed_window = int(completed.get("window_days") or 30)
    completed_note = (
        f"{len(completed_list)} in last {completed_window} days · {completed_login}"
    )

    if backup.get("latest"):
        size = backup.get("size_bytes")
        if size is not None:
            if size >= 1024 * 1024:
                size_text = f"{size / (1024 * 1024):.1f} MB"
            elif size >= 1024:
                size_text = f"{round(size / 1024)} KB"
            else:
                size_text = f"{size} B"
        else:
            size_text = "size unknown"
        backup_body = (
            f'<p class="backup-line">{_time_element(backup.get("latest"), now)}</p>'
            f'<p class="note">{_e(size_text)} · {int(backup.get("count", 0))} archive{"s" if int(backup.get("count", 0)) != 1 else ""} kept.</p>'
        )
    else:
        backup_body = '<p class="empty">No backup found.</p>'

    if mixed_currency:
        gcp_fact_detail = " · ".join(
            format_money(float(total), currency)
            for currency, total in sorted(totals_by_currency.items())
        )
    else:
        gcp_fact_detail = gcp_unit or gcp_caption.split(".")[0]
    if mixed_currency and multi_account:
        gcp_balance_html = ""
    else:
        gcp_balance_html = (
            f'<div class="balance"><span class="amount">{_e(gcp_amount)}</span>'
            f'<span class="currency">{_e(gcp_unit)}</span></div>'
        )
    facts = f'''<div class="facts">
  <div class="fact"><span class="fact-label">GCP credits</span><span class="fact-value">{_e(gcp_amount)}</span><span class="fact-detail">{_e(gcp_fact_detail)}</span></div>
  <div class="fact"><span class="fact-label">Upcoming events</span><span class="fact-value">{len(calendar_events)}</span><span class="fact-detail">next 7 days</span></div>
  <div class="fact"><span class="fact-label">Watches</span><span class="fact-value">{sum(1 for spec in watches if spec["enabled"])}</span><span class="fact-detail">of {len(watches)} configured</span></div>
  <div class="fact"><span class="fact-label">Latest backup</span><span class="fact-value">{_time_element(backup.get("latest"), now, include_relative=False) if backup.get("latest") else "None"}</span><span class="fact-detail">daily at 03:15 UTC</span></div>
</div>'''

    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Telegram assistant</title>
<link rel="stylesheet" href="/static/dashboard.css">
</head>
<body>
<div class="wrap">
<header class="top">
  <div>
    <h1>Telegram assistant</h1>
    <p class="lede">What it is set up to check, and the last result of each check.</p>
  </div>
  <div class="meta">
    <span class="updated">Updated {_e(now_local.strftime("%d %b, %H:%M"))} Oslo</span>
    <a class="button button-secondary" href="/news">Horizon news</a>
    <a class="button button-secondary" href="https://tracker.jiaqiz.duckdns.org/">Bug tracker</a>
    <a class="button" href="/">Refresh</a>
  </div>
</header>
{facts}
<div class="layout">
  <aside class="rail">
    <section class="section">
      <div class="section-head"><h2>Schedule</h2><span class="section-note">{enabled_jobs}/{len(jobs)} enabled · <a href="/manage">Manage</a></span></div>
      <ul class="jobs">
        {"".join(job_rows)}
      </ul>
    </section>
    <section class="section">
      <div class="section-head"><h2>Backup</h2><span class="section-note">Daily at 03:15 UTC</span></div>
      {backup_body}
    </section>
  </aside>
  <main>
    <section class="section completed-issues">
      <div class="section-head"><h2>Completed issues</h2><span class="section-note">{_e(completed_note)}</span></div>
      {completed_body}
    </section>
    <section class="section gcp">
      <div class="section-head"><h2>GCP credits</h2><span class="section-note">Checked {gcp_checked}</span></div>
      {gcp_balance_html}
      <p class="caption">{_e(gcp_caption)}</p>
      {error_block}
      {gcp_body_html}
      {chart_html}
      {gcp_alert_note}
      {gcp_links_html}
    </section>
    <section class="section">
      <div class="section-head"><h2>Calendar</h2><span class="section-note">{len(calendar_events)} upcoming</span></div>
      {calendar_body}
      {feed_note}
    </section>
    <section class="section">
      <div class="section-head"><h2>Watches</h2><span class="section-note">{sum(1 for spec in watches if spec["enabled"])} enabled</span></div>
      {watches_body}
    </section>
    <section class="section">
      <div class="section-head"><h2>Aurora</h2><span class="section-note">Ålesund</span></div>
      {aurora_body}
    </section>
    <section class="section">
      <div class="section-head"><h2>T3</h2><span class="section-note">{_e("Updates on" if thread_notifications else "Updates off")}</span></div>
      <p class="note">{_e(t3_note)}</p>
      {t3_body}
    </section>
  </main>
</div>
<footer class="footer">
  <span>Times are Europe/Oslo unless noted.</span>
  <span>Public read-only view. <a href="/manage">Manage schedules</a> requires admin sign-in.</span>
</footer>
</div>
</body>
</html>'''


def render_manage_dashboard(status: dict, user_email: str = "") -> str:
    now = parse_datetime(status.get("generated_at")) or utc_now()
    now_local = now.astimezone(TIMEZONE)
    rows = []
    for job in status.get("jobs", []):
        enabled = job.get("enabled", True) is not False
        if job["summary"].startswith("Not run yet"):
            last = '<span class="muted">Not run yet</span>'
        else:
            last = _time_element(job["last_run"], now)
        state_label = "Enabled" if enabled else "Disabled"
        next_value = "false" if enabled else "true"
        button_label = "Disable" if enabled else "Enable"
        button_class = "button button-secondary" if enabled else "button"
        rows.append(
            f'''<li class="schedule-item">
  <div class="schedule-info">
    <div class="job-head"><span class="job-name">{_e(job["title"])}</span><span class="job-interval">{_e(_interval_label(job["interval_seconds"]))} · {state_label}</span></div>
    <p class="job-result">{_e(job.get("description") or "")}</p>
    <p class="job-time">Last run: {last}</p>
  </div>
  <form class="schedule-form" method="post" action="/api/schedules">
    <input type="hidden" name="job" value="{_e(job["id"])}" />
    <input type="hidden" name="enabled" value="{next_value}" />
    <button type="submit" class="{button_class}">{button_label}</button>
  </form>
</li>'''
        )
    email_note = f"Signed in as {_e(user_email)}." if user_email else ""
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Schedule controls · Telegram assistant</title>
<link rel="stylesheet" href="/static/dashboard.css">
</head>
<body>
<div class="wrap">
<header class="top">
  <div>
    <h1>Schedule controls</h1>
    <p class="lede">Pause or resume each automatic check. Disabled checks keep their last result.</p>
  </div>
  <div class="meta">
    <span class="updated">Updated {_e(now_local.strftime("%d %b, %H:%M"))} Oslo</span>
    <a class="button button-secondary" href="/">Back to dashboard</a>
  </div>
</header>
<section class="section manage-section">
  <div class="section-head"><h2>Checks</h2><span class="section-note">{email_note}</span></div>
  <ul class="schedule-list">{"".join(rows)}</ul>
</section>
<footer class="footer">
  <span>Times are Europe/Oslo unless noted.</span>
  <span>Changes apply on the next scheduler tick.</span>
</footer>
</div>
</body>
</html>'''


class DashboardHandler(BaseHTTPRequestHandler):
    state_dir = STATE_DIR
    calendars_file = DEFAULT_CALENDARS_FILE
    backups_dir = DEFAULT_BACKUPS_DIR
    horizon_summary_dir = DEFAULT_HORIZON_SUMMARY_DIR

    def log_message(self, fmt: str, *args) -> None:
        # Keep request logs quiet; startup/shutdown logs are enough.
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _admin_email(self) -> str:
        return (self.headers.get("Remote-Email") or "").strip().lower()

    def _send_json(self, status: int, payload) -> None:
        body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send(200, "application/json; charset=utf-8", b'{"ok":true}\n')
            return
        if path == "/api/status":
            payload = collect_status(
                state_dir=self.state_dir,
                calendars_file=self.calendars_file,
                backups_dir=self.backups_dir,
            )
            self._send_json(200, payload)
            return
        if path in ("/manage", "/manage/"):
            email = self._admin_email()
            if not email:
                self._send(
                    403,
                    "text/html; charset=utf-8",
                    b"<!doctype html><meta charset=utf-8><title>Admin sign-in required</title>"
                    b"<p>Admin sign-in required. <a href=\"https://jiaqiz.duckdns.org/login\">Sign in</a></p>\n",
                )
                return
            payload = collect_status(
                state_dir=self.state_dir,
                calendars_file=self.calendars_file,
                backups_dir=self.backups_dir,
            )
            body = render_manage_dashboard(payload, email).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/api/schedules":
            if not self._admin_email():
                self._send_json(403, {"error": "Admin sign-in required"})
                return
            self._send_json(200, schedule_store.load_schedule(self.state_dir))
            return
        if path in HORIZON_ASSETS:
            filename, content_type = HORIZON_ASSETS[path]
            try:
                body = (WEB_DIR / "horizon" / filename).read_bytes()
            except OSError:
                self._send(404, "text/plain; charset=utf-8", b"Not found\n")
                return
            self._send(200, content_type, body)
            return
        if path in ("/news/archive", "/news/archive/"):
            body = render_horizon_archive(self.horizon_summary_dir).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path in ("/news", "/news/"):
            body = render_horizon_news(self.horizon_summary_dir).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path.startswith("/news/"):
            date = path[len("/news/"):].strip("/")
            if HORIZON_DATE_RE.fullmatch(date) and dict(_horizon_digests(self.horizon_summary_dir)).get(date):
                body = render_horizon_news(self.horizon_summary_dir, date).encode("utf-8")
                self._send(200, "text/html; charset=utf-8", body)
                return
            self._send(404, "text/plain; charset=utf-8", b"Briefing not found\n")
            return
        if path == "/":
            payload = collect_status(
                state_dir=self.state_dir,
                calendars_file=self.calendars_file,
                backups_dir=self.backups_dir,
            )
            body = render_dashboard(payload).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/static/dashboard.css":
            try:
                body = DASHBOARD_CSS.read_bytes()
            except OSError:
                self._send(404, "text/plain; charset=utf-8", b"Not found\n")
                return
            self._send(200, "text/css; charset=utf-8", body)
            return
        self._send(404, "text/plain; charset=utf-8", b"Not found\n")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/schedules":
            self._send_json(404, {"error": "Not found"})
            return
        email = self._admin_email()
        if not email:
            self._send_json(403, {"error": "Admin sign-in required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > 8192:
            self._send_json(400, {"error": "Invalid request body"})
            return
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        content_type = (self.headers.get("Content-Type") or "").lower()
        wants_json = (
            "application/json" in content_type
            or "application/json" in (self.headers.get("Accept") or "").lower()
        )
        try:
            if "application/json" in content_type:
                data = json.loads(raw)
            else:
                parsed = parse_qs(raw, keep_blank_values=True)
                data = {key: values[-1] for key, values in parsed.items() if values}
            if not isinstance(data, dict):
                raise ValueError("body must be an object")
        except (json.JSONDecodeError, ValueError) as error:
            self._send_json(400, {"error": f"Invalid payload: {error}"})
            return
        job_id = str(data.get("job") or "").strip()
        allowed_jobs = {meta["id"] for meta in JOBS}
        if job_id not in allowed_jobs:
            self._send_json(400, {"error": "Unknown job"})
            return
        try:
            if "enabled" in data:
                value = data.get("enabled")
                if isinstance(value, bool):
                    enabled = value
                else:
                    text = str(value).strip().lower()
                    if text in ("1", "true", "yes", "on"):
                        enabled = True
                    elif text in ("0", "false", "no", "off"):
                        enabled = False
                    else:
                        raise ValueError("enabled must be true or false")
            elif str(data.get("action") or "") == "toggle":
                enabled = not schedule_store.job_enabled(job_id, self.state_dir)
            else:
                raise ValueError("missing enabled")
        except ValueError as error:
            self._send_json(400, {"error": str(error)})
            return
        schedule = schedule_store.set_job_enabled(
            job_id,
            enabled,
            updated_by=email,
            state_dir=self.state_dir,
        )
        if wants_json:
            self._send_json(200, {"ok": True, "schedule": schedule})
            return
        self.send_response(303)
        self.send_header("Location", "/manage")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default=os.environ.get("WEB_BIND", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WEB_PORT", "8080")))
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument(
        "--calendars-file",
        type=Path,
        default=DEFAULT_CALENDARS_FILE,
    )
    parser.add_argument("--backups-dir", type=Path, default=DEFAULT_BACKUPS_DIR)
    parser.add_argument(
        "--horizon-summary-dir",
        type=Path,
        default=DEFAULT_HORIZON_SUMMARY_DIR,
    )
    args = parser.parse_args(argv)
    DashboardHandler.state_dir = args.state_dir
    DashboardHandler.calendars_file = args.calendars_file
    DashboardHandler.backups_dir = args.backups_dir
    DashboardHandler.horizon_summary_dir = args.horizon_summary_dir
    server = ThreadingHTTPServer((args.bind, args.port), DashboardHandler)
    print(f"web dashboard listening on http://{args.bind}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
