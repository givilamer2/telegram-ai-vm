#!/usr/bin/env python3
"""Warn when remaining Google Cloud trial credits fall below the threshold.

The actual credit balance is read on the T3 VM (which holds the signed-in
Cloud Console browser session) through the restricted SSH query key; this
module runs on the free VM in the proactive daemon.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import t3_sentinel  # noqa: E402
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
STATE_FILE = "gcp-credits.json"
CONSOLE_URL = (
    "https://console.cloud.google.com/billing/01B052-8966BC-5C53DA/credits"
    "?project=robust-helix-466315-c6"
)


def fetch_credits(query_fn=None) -> dict:
    runner = query_fn or t3_sentinel.query
    payload = runner("gcp-credits", timeout=120)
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


def build_alert(payload: dict, threshold: float) -> str:
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    money = format_money(total, currency)
    threshold_text = f"${threshold:g}"
    lines = [
        f"**GCP credits low** — {money} left, below the {threshold_text} threshold."
    ]
    credits = payload.get("credits")
    if isinstance(credits, list):
        for credit in credits:
            if not isinstance(credit, dict):
                continue
            try:
                remaining = float(credit.get("remaining") or 0)
            except (TypeError, ValueError):
                continue
            if credit.get("active") is False or remaining <= 0:
                continue
            line = (
                f"- {credit_label(credit)}: "
                f"{format_money(remaining, currency)}"
            )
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
    link = str(payload.get("console_url") or CONSOLE_URL)
    if link.startswith("https://"):
        lines.append(f"[Open billing credits]({link})")
    return "\n".join(lines)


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
    query_fn=None,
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
    }
    try:
        payload = fetch_credits(query_fn)
    except Exception as error:
        state["reason"] = "credit check failed"
        state["errors"].append(str(error))
        log(f"gcp-credits: check failed: {error}")
        if not dry_run:
            atomic_write_json(path, state)
        return state
    total = float(payload["total_remaining"])
    below = total < threshold
    state.update(
        {
            "currency": str(payload.get("currency") or ""),
            "total_remaining": total,
            "credits": payload.get("credits") if isinstance(payload.get("credits"), list) else [],
            "below_threshold": below,
            "console_url": str(payload.get("console_url") or CONSOLE_URL),
            "source_checked_at": payload.get("checked_at"),
        }
    )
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
