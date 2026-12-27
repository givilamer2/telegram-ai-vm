#!/usr/bin/env python3
"""Warn when remaining Google Cloud trial credits fall below the threshold.

Balances are read by the dedicated `gcp-credits` sidecar containers in the
same Oracle k3s pod (signed-in Cloud Console browser sessions) and exposed on
the shared pod loopback at http://127.0.0.1:9320/credits (primary) and
http://127.0.0.1:9322/credits (second account). This module runs in the
proactive worker and handles state, alerts, and daily reports.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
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
DEFAULT_BILLING_ACCOUNT = "01B052-8966BC-5C53DA"
DEFAULT_PROJECT = "robust-helix-466315-c6"
CONSOLE_URL = (
    f"https://console.cloud.google.com/billing/{DEFAULT_BILLING_ACCOUNT}/credits"
    f"?project={DEFAULT_PROJECT}"
)
CREDITS_URL = os.environ.get(
    "GCP_CREDITS_URL", "http://127.0.0.1:9320/credits"
)
CREDITS_TIMEOUT_SECONDS = float(
    os.environ.get("GCP_CREDITS_TIMEOUT_SECONDS", "120")
)


def _console_url(billing_account: str, project: str = "") -> str:
    billing = str(billing_account or "").strip()
    if not billing:
        return ""
    url = f"https://console.cloud.google.com/billing/{billing}/credits"
    project = str(project or "").strip()
    if project:
        url += "?project=" + urllib.parse.quote(project)
    return url


def load_targets() -> list[dict]:
    """Return configured credit sidecar targets.

    GCP_CREDITS_TARGETS is a JSON list of objects with id, label, url and
    optional billing_account/project metadata. The legacy single
    GCP_CREDITS_URL remains the fallback for one-account deployments.
    """
    raw = os.environ.get("GCP_CREDITS_TARGETS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"GCP_CREDITS_TARGETS is invalid JSON: {error}") from error
        targets: list[dict] = []
        if isinstance(parsed, list):
            for index, item in enumerate(parsed):
                if isinstance(item, str):
                    item = {"url": item}
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                targets.append(
                    {
                        "id": str(item.get("id") or f"account-{index + 1}"),
                        "label": str(item.get("label") or f"Account {index + 1}"),
                        "url": url,
                        "billing_account": str(item.get("billing_account") or ""),
                        "project": str(item.get("project") or ""),
                    }
                )
        if targets:
            return targets
    return [
        {
            "id": "primary",
            "label": "Primary",
            "url": CREDITS_URL,
            "billing_account": DEFAULT_BILLING_ACCOUNT,
            "project": DEFAULT_PROJECT,
        }
    ]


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
        if isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
            return payload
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
    if isinstance(payload.get("accounts"), list):
        if not payload["accounts"]:
            raise RuntimeError("gcp-credits response has no accounts")
        return payload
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


def _account_views(payload: dict) -> list[dict]:
    raw = payload.get("accounts")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return [payload]


def _account_label(account: dict, index: int = 0) -> str:
    return str(
        account.get("label")
        or account.get("id")
        or account.get("billing_account")
        or f"Account {index + 1}"
    )


def build_alert(payload: dict, threshold: float) -> str:
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    money = format_money(total, currency)
    threshold_text = f"${threshold:g}"
    views = _account_views(payload)
    if len(views) <= 1:
        lines = [
            f"**GCP credits low** — {money} left, below the {threshold_text} threshold."
        ]
        lines.extend(credit_lines(views[0] if views else payload))
        link = str(payload.get("console_url") or CONSOLE_URL)
        if link.startswith("https://"):
            lines.append(f"[Open billing credits]({link})")
        return "\n".join(lines)
    lines = [
        f"**GCP credits low** — {money} left across {len(views)} accounts, "
        f"below the {threshold_text} threshold."
    ]
    links: list[str] = []
    for index, account in enumerate(views):
        label = _account_label(account, index)
        account_currency = str(account.get("currency") or currency)
        try:
            account_total = float(account.get("total_remaining") or 0)
            lines.append(
                f"**{label}**: {format_money(account_total, account_currency)} remaining"
            )
        except (TypeError, ValueError):
            lines.append(f"**{label}**: balance unavailable")
        lines.extend(credit_lines(account))
        link = str(account.get("console_url") or payload.get("console_url") or "")
        if link.startswith("https://") and link not in links:
            links.append(link)
    for link in links:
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
    views = _account_views(payload)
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
    if len(views) <= 1:
        lines.extend(credit_lines(views[0] if views else payload))
    else:
        for index, account in enumerate(views):
            label = _account_label(account, index)
            account_currency = str(account.get("currency") or currency)
            try:
                account_total = float(account.get("total_remaining") or 0)
                lines.append(
                    f"**{label}**: {format_money(account_total, account_currency)} remaining"
                )
            except (TypeError, ValueError):
                lines.append(f"**{label}**: balance unavailable")
            lines.extend(credit_lines(account))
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


def _account_from_payload(
    target: dict, payload: dict, checked_at: str
) -> dict:
    billing = str(
        payload.get("billing_account") or target.get("billing_account") or ""
    )
    project = str(payload.get("project") or target.get("project") or "")
    console_url = str(payload.get("console_url") or "")
    if not console_url:
        console_url = _console_url(billing, project)
    return {
        "id": str(target.get("id") or "primary"),
        "label": str(target.get("label") or target.get("id") or "Primary"),
        "billing_account": billing,
        "project": project,
        "checked_at": payload.get("checked_at") or checked_at,
        "currency": str(payload.get("currency") or ""),
        "total_remaining": float(payload["total_remaining"]),
        "credits": payload.get("credits")
        if isinstance(payload.get("credits"), list)
        else [],
        "console_url": console_url,
        "error": None,
    }


def _error_account(target: dict, checked_at: str, error: Exception) -> dict:
    billing = str(target.get("billing_account") or "")
    project = str(target.get("project") or "")
    return {
        "id": str(target.get("id") or "account"),
        "label": str(target.get("label") or target.get("id") or "Account"),
        "billing_account": billing,
        "project": project,
        "checked_at": checked_at,
        "currency": "",
        "total_remaining": None,
        "credits": [],
        "console_url": _console_url(billing, project),
        "error": str(error),
    }


def _combine_accounts(accounts: list[dict], checked_at: str) -> dict:
    successes = [
        account
        for account in accounts
        if not account.get("error") and account.get("total_remaining") is not None
    ]
    error_lines = [
        f"{account.get('label') or account.get('id') or 'Account'}: {account.get('error')}"
        for account in accounts
        if account.get("error")
    ]
    if not successes:
        return {
            "total_remaining": None,
            "currency": "",
            "credits": [],
            "console_url": "",
            "errors": error_lines,
            "checked_at": checked_at,
        }
    currencies = sorted(
        {str(account.get("currency") or "") for account in successes if account.get("currency")}
    )
    currency = currencies[0] if len(currencies) == 1 else "MIXED"
    total = round(
        sum(float(account.get("total_remaining") or 0) for account in successes),
        6,
    )
    if len(accounts) == 1:
        credits = list(successes[0].get("credits") or [])
    else:
        credits = []
        for account in successes:
            for credit in account.get("credits") or []:
                if isinstance(credit, dict):
                    item = dict(credit)
                    item["account_id"] = account.get("id")
                    item["account_label"] = account.get("label")
                    credits.append(item)
    return {
        "total_remaining": total,
        "currency": currency,
        "credits": credits,
        "console_url": str(successes[0].get("console_url") or ""),
        "errors": error_lines,
        "checked_at": str(successes[0].get("checked_at") or checked_at),
    }


def run_once(
    *,
    now: datetime | None = None,
    fetch_fn=None,
    notify_fn=notify,
    dry_run: bool = False,
    threshold: float | None = None,
    cooldown_minutes: int | None = None,
    targets: list | None = None,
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
        "accounts": [],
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
    legacy_single = fetch_fn is not None and targets is None
    if legacy_single:
        try:
            payload = fetch_credits(fetch_fn)
            target = {
                "id": "primary",
                "label": "Primary",
                "url": CREDITS_URL,
                "billing_account": DEFAULT_BILLING_ACCOUNT,
                "project": DEFAULT_PROJECT,
            }
            accounts = [
                _account_from_payload(target, payload, current.isoformat())
            ]
        except Exception as error:
            state["reason"] = "credit check failed"
            state["errors"].append(str(error))
            log(f"gcp-credits: check failed: {error}")
            if not dry_run:
                atomic_write_json(path, state)
            return state
    else:
        resolved_targets = targets if targets is not None else load_targets()
        accounts = []
        for index, raw_target in enumerate(resolved_targets):
            if isinstance(raw_target, str):
                raw_target = {"url": raw_target}
            if not isinstance(raw_target, dict):
                continue
            target = {
                "id": str(raw_target.get("id") or f"account-{index + 1}"),
                "label": str(raw_target.get("label") or f"Account {index + 1}"),
                "url": str(raw_target.get("url") or CREDITS_URL),
                "billing_account": str(raw_target.get("billing_account") or ""),
                "project": str(raw_target.get("project") or ""),
            }
            try:
                if fetch_fn is not None:
                    payload = fetch_credits(lambda t=target: fetch_fn(t))
                else:
                    payload = fetch_credits(url=target["url"])
                accounts.append(
                    _account_from_payload(target, payload, current.isoformat())
                )
            except Exception as error:
                accounts.append(
                    _error_account(target, current.isoformat(), error)
                )
                log(
                    f"gcp-credits: {target['label']} check failed: {error}"
                )
    state["accounts"] = accounts
    combined = _combine_accounts(accounts, current.isoformat())
    successes = [
        account
        for account in accounts
        if not account.get("error") and account.get("total_remaining") is not None
    ]
    if not successes:
        state["reason"] = "credit check failed"
        state["errors"] = combined["errors"] or ["credit check failed"]
        log(f"gcp-credits: check failed: {'; '.join(state['errors'])}")
        if not dry_run:
            atomic_write_json(path, state)
        return state

    total = float(combined["total_remaining"])
    currency = str(combined["currency"] or "")
    state.update(
        {
            "currency": currency,
            "total_remaining": total,
            "credits": combined["credits"],
            "accounts": accounts,
            "errors": combined["errors"],
            "console_url": combined["console_url"] or CONSOLE_URL,
            "source_checked_at": combined["checked_at"],
        }
    )
    if combined["errors"]:
        # Preserve the last known balances, but do not record a misleading
        # combined history point or fire low-balance alerts while an account
        # is unavailable (for example, a signed-out browser profile).
        state["below_threshold"] = bool(previous.get("below_threshold", False))
        state["reason"] = (
            f"partial credit check ({len(successes)} of {len(accounts)} accounts ok)"
        )
        log(f"gcp-credits: {state['reason']}: {'; '.join(combined['errors'])}")
        if not dry_run:
            atomic_write_json(path, state)
        return state

    below = total < threshold
    state["below_threshold"] = below
    alert_payload = {
        "total_remaining": total,
        "currency": currency,
        "credits": combined["credits"],
        "accounts": accounts,
        "console_url": combined["console_url"] or CONSOLE_URL,
    }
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
        text = build_alert(alert_payload, threshold)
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
                alert_payload, threshold, current, baseline_total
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
