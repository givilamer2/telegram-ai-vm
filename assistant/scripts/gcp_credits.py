#!/usr/bin/env python3
"""Warn when remaining Google Cloud trial credits fall below the threshold.

The balance is read by the dedicated `gcp-credits` sidecar container in the
same Oracle k3s pod (signed-in Cloud Console browser session) and exposed on
the shared pod loopback at http://127.0.0.1:9320/credits. This module runs in
the proactive worker and only handles state, alerts, and daily reports.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    atomic_write_json,
    load_json,
    log,
    notify,
    parse_datetime,
    utc_now,
)

THRESHOLD = float(os.environ.get("GCP_CREDITS_THRESHOLD", "50"))
COOLDOWN_MINUTES = int(os.environ.get("GCP_CREDITS_COOLDOWN_MINUTES", "720"))
REPORT_HOUR = int(os.environ.get("GCP_CREDITS_REPORT_HOUR", "9"))
HISTORY_DAYS = int(os.environ.get("GCP_CREDITS_HISTORY_DAYS", "14"))
BASELINE_TOLERANCE_MINUTES = int(
    os.environ.get("GCP_CREDITS_BASELINE_TOLERANCE_MINUTES", "180")
)
STATE_FILE = "gcp-credits.json"
HISTORY_FILE = "gcp-credits-history.json"
CONSOLE_URL = (
    "https://console.cloud.google.com/billing/01B052-8966BC-5C53DA/credits"
    "?project=robust-helix-466315-c6"
)
CREDITS_URL = os.environ.get(
    "GCP_CREDITS_URL", "http://127.0.0.1:9320/credits"
)
CREDITS_TIMEOUT_SECONDS = float(
    os.environ.get("GCP_CREDITS_TIMEOUT_SECONDS", "120")
)


def fetch_local_credits(
    url: str | None = None, timeout: float | None = None
) -> dict:
    target = url or CREDITS_URL
    limit = CREDITS_TIMEOUT_SECONDS if timeout is None else timeout
    request = urllib.request.Request(
        target, headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=limit) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", errors="replace")
        except OSError:
            pass
        try:
            payload = json.loads(detail)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("error"):
            raise RuntimeError(str(payload["error"])) from error
        snippet = " ".join(detail.split())[:300]
        raise RuntimeError(
            f"gcp-credits service returned HTTP {error.code}: {snippet or error.reason}"
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(
            f"gcp-credits service unreachable at {target}: {reason}"
        ) from error
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        raise RuntimeError("gcp-credits returned invalid JSON") from error


def fetch_credits(fetch_fn=None, *, url: str | None = None) -> dict:
    payload = fetch_fn() if fetch_fn is not None else fetch_local_credits(url)
    if not isinstance(payload, dict):
        raise RuntimeError("gcp-credits returned a non-object response")
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    if payload.get("total_remaining") is None:
        raise RuntimeError("gcp-credits response is missing total_remaining")
    return payload


def format_money(amount: float, currency: str = "") -> str:
    text = f"${float(amount):,.2f}"
    if currency and currency.upper() != "USD":
        text += f" {currency.upper()}"
    return text


def credit_label(credit: dict) -> str:
    name = str(credit.get("display_name") or "").strip()
    if name.startswith("GCP Free Credit"):
        return "Welcome credit"
    if name.startswith("Google Developer Program"):
        return "Google Developer Program"
    name = re.sub(r"\s*-\s*CREDIT_TYPE_[A-Z0-9_]+$", "", name)
    return name or "Credit"


def short_date(value) -> str:
    parsed = parse_datetime(value)
    if parsed is None:
        return ""
    return f"{parsed.day} {parsed.strftime('%b %Y')}"


def credit_lines(payload: dict) -> list[str]:
    currency = str(payload.get("currency") or "")
    lines: list[str] = []
    credits = payload.get("credits")
    if not isinstance(credits, list):
        return lines
    for credit in credits:
        if not isinstance(credit, dict):
            continue
        try:
            remaining = float(credit.get("remaining") or 0)
        except (TypeError, ValueError):
            continue
        if credit.get("active") is False or remaining <= 0:
            continue
        line = f"- {credit_label(credit)}: {format_money(remaining, currency)}"
        try:
            original = float(credit.get("value") or 0)
        except (TypeError, ValueError):
            original = 0
        if original > 0:
            line += f" of {format_money(original, currency)}"
        expires = short_date(credit.get("end_time"))
        if expires:
            line += f" (expires {expires})"
        lines.append(line)
    return lines


def build_alert(payload: dict, threshold: float) -> str:
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    money = format_money(total, currency)
    threshold_text = f"${threshold:g}"
    lines = [
        f"**GCP credits low** — {money} left, below the {threshold_text} threshold."
    ]
    lines.extend(credit_lines(payload))
    link = str(payload.get("console_url") or CONSOLE_URL)
    if link.startswith("https://"):
        lines.append(f"[Open billing credits]({link})")
    return "\n".join(lines)


def build_daily_report(
    payload: dict,
    threshold: float,
    now: datetime,
    baseline_total: float,
) -> str:
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    local_now = now.astimezone(TIMEZONE)
    lines = [
        f"**GCP credits daily report** — "
        f"{local_now.day} {local_now.strftime('%b %Y')}",
        f"Remaining: **{format_money(total, currency)}**",
    ]
    change = float(baseline_total) - total
    if change >= 0:
        lines.append(
            f"Previous day drain: **{format_money(change, currency)}** "
            f"(from {format_money(baseline_total, currency)} 24h ago)"
        )
    else:
        lines.append(
            f"Credits increased: **{format_money(-change, currency)}** "
            f"(from {format_money(baseline_total, currency)} 24h ago)"
        )
    lines.extend(credit_lines(payload))
    if total < threshold:
        lines.append(f"⚠️ Below the ${threshold:g} alert threshold.")
    return "\n".join(lines)


def load_history() -> list[dict]:
    data = load_json(STATE_DIR / HISTORY_FILE, [])
    if isinstance(data, dict):
        data = data.get("samples", [])
    if not isinstance(data, list):
        return []
    samples = []
    for item in data:
        if not isinstance(item, dict):
            continue
        stamp = parse_datetime(item.get("at"))
        try:
            total = float(item.get("total"))
        except (TypeError, ValueError):
            continue
        if stamp is None:
            continue
        samples.append(
            {
                "at": stamp.isoformat(),
                "total": total,
                "currency": str(item.get("currency") or ""),
            }
        )
    samples.sort(key=lambda item: item["at"])
    return samples


def record_history_sample(
    samples: list[dict], current: datetime, total: float, currency: str
) -> list[dict]:
    cutoff = current - timedelta(days=HISTORY_DAYS)
    kept = [
        sample
        for sample in samples
        if (parse_datetime(sample.get("at")) or current) >= cutoff
    ]
    kept.append(
        {
            "at": current.isoformat(),
            "total": round(float(total), 6),
            "currency": currency,
        }
    )
    kept.sort(key=lambda item: item["at"])
    return kept


def baseline_sample(
    samples: list[dict], current: datetime
) -> dict | None:
    target = current - timedelta(hours=24)
    tolerance = timedelta(minutes=BASELINE_TOLERANCE_MINUTES)
    best = None
    best_delta = None
    for sample in samples:
        stamp = parse_datetime(sample.get("at"))
        if stamp is None:
            continue
        delta = abs(stamp - target)
        if delta > tolerance:
            continue
        if best_delta is None or delta < best_delta:
            best = sample
            best_delta = delta
    return best


def evaluate(
    *,
    total: float,
    threshold: float,
    now: datetime,
    previous_alert: datetime | None,
    previously_below: bool,
    cooldown_minutes: int = COOLDOWN_MINUTES,
) -> tuple[bool, str]:
    if total >= threshold:
        return False, f"{total:.2f} at or above {threshold:g}"
    if not previously_below or previous_alert is None:
        return True, f"{total:.2f} below {threshold:g}"
    elapsed = (now - previous_alert).total_seconds() / 60
    if elapsed >= cooldown_minutes:
        return True, f"{total:.2f} below {threshold:g} (reminder)"
    return False, f"cooldown ({elapsed:.0f}/{cooldown_minutes} min)"


def run_once(
    *,
    now: datetime | None = None,
    fetch_fn=None,
    notify_fn=notify,
    dry_run: bool = False,
    threshold: float | None = None,
    cooldown_minutes: int | None = None,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=TIMEZONE)
    threshold = THRESHOLD if threshold is None else float(threshold)
    cooldown = COOLDOWN_MINUTES if cooldown_minutes is None else int(cooldown_minutes)
    path = STATE_DIR / STATE_FILE
    previous = load_json(path, {})
    if not isinstance(previous, dict):
        previous = {}
    state: dict = {
        "checked_at": current.isoformat(),
        "currency": previous.get("currency"),
        "total_remaining": None,
        "credits": [],
        "threshold": threshold,
        "cooldown_minutes": cooldown,
        "below_threshold": bool(previous.get("below_threshold", False)),
        "alert": False,
        "reason": "",
        "errors": [],
        "last_alert_at": previous.get("last_alert_at"),
        "last_alert_total": previous.get("last_alert_total"),
        "last_report_date": previous.get("last_report_date"),
        "last_report_at": previous.get("last_report_at"),
        "last_report_drain": previous.get("last_report_drain"),
        "report_sent": False,
    }
    try:
        payload = fetch_credits(fetch_fn)
    except Exception as error:
        state["reason"] = "credit check failed"
        state["errors"].append(str(error))
        log(f"gcp-credits: check failed: {error}")
        if not dry_run:
            atomic_write_json(path, state)
        return state
    total = float(payload["total_remaining"])
    below = total < threshold
    currency = str(payload.get("currency") or "")
    state.update(
        {
            "currency": currency,
            "total_remaining": total,
            "credits": payload.get("credits") if isinstance(payload.get("credits"), list) else [],
            "below_threshold": below,
            "console_url": str(payload.get("console_url") or CONSOLE_URL),
            "source_checked_at": payload.get("checked_at"),
        }
    )
    samples = record_history_sample(load_history(), current, total, currency)
    if not dry_run:
        atomic_write_json(STATE_DIR / HISTORY_FILE, samples)
    alert, reason = evaluate(
        total=total,
        threshold=threshold,
        now=current,
        previous_alert=parse_datetime(state.get("last_alert_at")),
        previously_below=bool(previous.get("below_threshold", False)),
        cooldown_minutes=cooldown,
    )
    state["reason"] = reason
    if alert:
        text = build_alert(payload, threshold)
        if dry_run:
            print(f"[dry-run gcp-credits] {text}")
            ok = True
        else:
            ok = notify_fn(text, priority="urgent")
        state["alert"] = bool(ok)
        if ok:
            state["last_alert_at"] = current.isoformat()
            state["last_alert_total"] = total
            state["last_alert_text"] = text
        else:
            state["errors"].append("notification failed")
    else:
        log(f"gcp-credits: {reason}")
    local_now = current.astimezone(TIMEZONE)
    local_date = local_now.date().isoformat()
    if (
        local_now.hour >= REPORT_HOUR
        and state.get("last_report_date") != local_date
    ):
        baseline = baseline_sample(samples, current)
        if baseline is None:
            log("gcp-credits: daily report waiting for 24h history")
        else:
            baseline_total = float(baseline["total"])
            report_text = build_daily_report(
                payload, threshold, current, baseline_total
            )
            if dry_run:
                print(f"[dry-run gcp-report] {report_text}")
                report_ok = True
            else:
                report_ok = notify_fn(report_text, priority="normal")
            state["report_sent"] = bool(report_ok)
            if report_ok:
                state["last_report_date"] = local_date
                state["last_report_at"] = current.isoformat()
                state["last_report_drain"] = baseline_total - total
                state["last_report_text"] = report_text
            else:
                state["errors"].append("daily report notification failed")
    if not dry_run:
        atomic_write_json(path, state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--threshold", type=float, default=THRESHOLD)
    parser.add_argument("--cooldown", type=int, default=COOLDOWN_MINUTES)
    args = parser.parse_args(argv)
    state = run_once(
        dry_run=args.dry_run,
        threshold=args.threshold,
        cooldown_minutes=args.cooldown,
    )
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 1 if state["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
