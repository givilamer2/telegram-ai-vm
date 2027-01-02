#!/usr/bin/env python3
"""Durable attention-item store and live Telegram dashboard renderer.

The owner wants Telegram to behave like a live dashboard: only items that
currently need owner attention are shown, grouped by category and edited in
place on a single pinned message.  This module owns the shared JSON state
``STATE_DIR/attention.json`` (task #21), its CLI, a small tracker collector,
and the Telegram HTML renderer used by ``t3_chat_bridge.py``.

Every mutation takes an advisory file lock and atomically replaces the JSON
file (mode 0600).  The module is stdlib-only.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import (  # noqa: E402
    STATE_DIR,
    atomic_write_json,
    log,
    parse_datetime,
    utc_now,
)

STATE_FILE = "attention.json"
STATE_VERSION = 1
TELEGRAM_MAX_CHARS = 4096
DASHBOARD_MAX_CHARS = 4000
TIMESTAMP_RESERVE = 64
DASHBOARD_HEADER = "Needs your attention"
CREDIT_BURN_HEADER = "GCP Credit Burn"
MAX_CREDIT_LINES = 4
MAX_CREDIT_LINE_CHARS = 240
QUIET_MESSAGE = "<b>All clear</b>"
TELEGRAM_ATTENTION_CATEGORIES = (
    "unplanned_reset",
    "login_2fa",
    "quota_bucket_open",
)
TELEGRAM_ATTENTION_LABELS = {
    "unplanned_reset": "Unplanned usage resets",
    "login_2fa": "2FA login",
    "quota_bucket_open": "Quota bucket open",
}
MAX_TITLE_CHARS = 140
MAX_DETAIL_CHARS = 240
MAX_URL_CHARS = 400
MAX_STORED_TEXT_CHARS = 4000
MAX_TTL_SECONDS = 365 * 24 * 3600
DEFAULT_TRACKER_PUBLIC_URL = "https://tracker.jiaqiz.duckdns.org"
DEFAULT_TRACKER_TIMEOUT = 15.0
GENERIC_GCP_BILLING_URL = "https://console.cloud.google.com/billing"
KNOWN_PORTAL_PUBLIC_URLS = {
    "google": "https://bughunters.google.com/",
    "google bbp": "https://bughunters.google.com/",
    "google-bbp": "https://bughunters.google.com/",
    "google_bbp": "https://bughunters.google.com/",
    "bughunters": "https://bughunters.google.com/",
    "microsoft": "https://www.microsoft.com/en-us/msrc/bounty",
    "microsoft bbp / msrc": "https://www.microsoft.com/en-us/msrc/bounty",
    "meta": "https://bugbounty.meta.com/",
    "meta bbp": "https://bugbounty.meta.com/",
    "hackerone": "https://hackerone.com/",
    "hackerone trial pool": "https://hackerone.com/",
    "hackerone_trial": "https://hackerone.com/",
    "bugcrowd": "https://bugcrowd.com/",
    "immunefi": "https://bugs.immunefi.com/",
    "yandex": "https://yandex.com/bugbounty/",
    "yandex bbp": "https://yandex.com/bugbounty/",
    "zoho": "https://bugbounty.zoho.com/",
    "zoho bugbase": "https://bugbounty.zoho.com/",
}
BOUNTY_APPROVAL_PREFIX = "bounty-approval-"
CARD_STATUS_KEY = "status"
CARD_BOUNTY_KEY = "bounty_approvals"
CARD_ITEM_PREFIX = "item:"
CARD_REFRESH_CALLBACK = "att:r"
CARD_DISMISS_PREFIX = "att:d:"
CARD_TOKEN_LENGTH = 16
MAX_CALLBACK_DATA_BYTES = 64
CARD_ITEM_TITLE_LIMIT = 180
CARD_ITEM_DETAIL_LIMIT = 600
CARD_ITEM_MAX_CHARS = 1000
BOUNTY_CONDENSED_NAME_LIMIT = 48
MAX_BOUNTY_BREAKDOWN_PORTALS = 8

CATEGORY_ORDER = (
    "Approvals / Bounty",
    "Logins / Human Gates",
    "Decisions / Blockers",
    "Quota / Health Warnings",
    "Reminders / Calendar",
    "Updates",
)

_CATEGORY_ALIASES = {
    "approval": "Approvals / Bounty",
    "approvals": "Approvals / Bounty",
    "approvals / bounty": "Approvals / Bounty",
    "approvals/bounty": "Approvals / Bounty",
    "bounty": "Approvals / Bounty",
    "login": "Logins / Human Gates",
    "logins": "Logins / Human Gates",
    "logins / human gates": "Logins / Human Gates",
    "logins/human gates": "Logins / Human Gates",
    "human gate": "Logins / Human Gates",
    "human gates": "Logins / Human Gates",
    "portal": "Logins / Human Gates",
    "auth": "Logins / Human Gates",
    "decision": "Decisions / Blockers",
    "decisions": "Decisions / Blockers",
    "decisions / blockers": "Decisions / Blockers",
    "decisions/blockers": "Decisions / Blockers",
    "blocker": "Decisions / Blockers",
    "blockers": "Decisions / Blockers",
    "quota": "Quota / Health Warnings",
    "quotas": "Quota / Health Warnings",
    "quota / health warnings": "Quota / Health Warnings",
    "quota/health warnings": "Quota / Health Warnings",
    "health": "Quota / Health Warnings",
    "health warning": "Quota / Health Warnings",
    "health warnings": "Quota / Health Warnings",
    "warning": "Quota / Health Warnings",
    "warnings": "Quota / Health Warnings",
    "calendar": "Reminders / Calendar",
    "reminder": "Reminders / Calendar",
    "reminders": "Reminders / Calendar",
    "reminders / calendar": "Reminders / Calendar",
    "reminders/calendar": "Reminders / Calendar",
    "other": "Updates",
    "update": "Updates",
    "updates": "Updates",
    "watch": "Updates",
    "watches": "Updates",
}

_SEVERITY_ALIASES = {
    "critical": "critical",
    "crit": "critical",
    "p0": "critical",
    "urgent": "urgent",
    "high": "urgent",
    "error": "urgent",
    "p1": "urgent",
    "warning": "warning",
    "warn": "warning",
    "medium": "warning",
    "p2": "warning",
    "normal": "normal",
    "p3": "normal",
    "info": "info",
    "informational": "info",
    "low": "info",
}
URGENT_SEVERITIES = frozenset({"critical", "urgent"})
_SEVERITY_RANK = {"critical": 0, "urgent": 1, "warning": 2, "normal": 3, "info": 4}
_SEVERITY_LABELS = {
    "critical": "Critical",
    "urgent": "Urgent",
    "warning": "Warning",
    "normal": "",
    "info": "",
}

_ROUTINE_STATUS_PATTERNS = (
    re.compile(r"all\s+(?:clear|green|good|healthy)"),
    re.compile(
        r"all\s+systems\s+(?:clear|green|good|healthy|ok|normal|operational)"
    ),
    re.compile(r"everything(?:'s|\s+is)?\s+(?:clear|green|good|healthy|ok)"),
    re.compile(r"(?:system|systems|service|services)\s+(?:are\s+)?(?:ok|normal|healthy|operational|up)"),
    re.compile(r"nothing\s+needs\s+(?:your\s+)?attention"),
    re.compile(r"no\s+(?:action|attention)\s+(?:needed|required)"),
    re.compile(r"(?:status|update)\s*[:\-]?\s*(?:ok|green|healthy|all\s+clear|normal)"),
    re.compile(r"nothing\s+to\s+report"),
    re.compile(r"no\s+issues?(?:\s+found)?"),
    re.compile(r"running\s+normally"),
)
_UPDATED_LINE_RE = re.compile(r"\bupdated\b[\s\S]*$", re.IGNORECASE)
_PROACTIVE_JOB_FAILURE_RE = re.compile(
    r"^(?:warning\s*[:—–-]\s*)?proactive\s+job\s+failed\s*:",
    re.IGNORECASE,
)
_EMAIL_IN_TEXT_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_QUOTA_RESET_ACTION_RE = re.compile(
    r"(?:"
    r"\bsign(?:[-\s]?in|ed\s+out)\b"
    r"|\blog(?:[-\s]?in|ged\s+out)\b"
    r"|\bre-?auth(?:enticate|entication)?\b"
    r"|\bcaptcha\b|\bturnstile\b|\bchallenge\b"
    r"|\bhuman(?:\s+(?:verification|review|action|check))?\b"
    r"|\bverify\b|\bverification\b"
    r"|\bapprov(?:e|al)\b|\bdecision\b|\bdecide\b"
    r"|\bconfirm\b|\bchoose\b"
    r"|\bblocked\b|\bblocker\b"
    r"|\baction\s+(?:needed|required)\b"
    r"|\bneeds?\s+(?:your\s+)?attention\b"
    r"|\bfailed\b|\bfailure\b|\berror\b"
    r"|\bexhaust(?:ed|ion)?\b"
    r"|\bgcp\b|\bbilling\b|\bpayment\b|\bburn\b"
    r"|\bcredits?\b|\badd\s+credits?\b|\bupgrade\b"
    r"|\bexpir(?:ed|es|ing|y)\b"
    r")",
    re.IGNORECASE,
)
_QUOTA_RESET_HEADLINE_RE = re.compile(
    r"^(?:(?:routine\s+)?(?:quota|usage|rate[\s-]?limit|window)\s+"
    r"(?:reset|rollover|refill|replenish(?:ed)?)"
    r"|rolling\s+window\s+reset)\b"
    r"(?:\s*[—–:=\-].*)?$",
    re.IGNORECASE,
)
_NEXT_RESET_LINE_RE = re.compile(r"^next\s+reset\b.*$", re.IGNORECASE)
_QUOTA_WINDOW_TOKEN = (
    r"(?:\d+(?:\.\d+)?\s*(?:m|h|d|w)"
    r"|daily|hourly|weekly|monthly|session|rolling(?:\s+window)?)"
)
_QUOTA_WINDOW_RESET_RE = re.compile(
    rf"^{_QUOTA_WINDOW_TOKEN}"
    r"(?:\s*\([^)]{1,32}\))?\s*"
    r"(?:(?:usage|quota|window)\s*)?"
    r"(?:[:=\-—–]\s*)?"
    r"\d+(?:\.\d+)?\s*%\s*(?:used\s*)?"
    r"(?:→|->|=>|to)\s*"
    r"\d+(?:\.\d+)?\s*%\s*(?:used)?$",
    re.IGNORECASE,
)

# Strict Telegram allowlist: only these three owner-facing alert categories
# may appear on the pinned dashboard or in Telegram push alerts.  Everything
# else stays in ``attention.json`` for the web tracker.
_TELEGRAM_UNPLANNED_KINDS = frozenset(
    {
        "unplanned_reset",
        "unplanned_usage_reset",
        "usage_reset_anomaly",
        "unexpected_reset",
        "unexpected_full_reset",
        "reset_anomaly",
        "surprise_reset",
    }
)
_TELEGRAM_QUOTA_OPEN_KINDS = frozenset(
    {
        "quota_bucket_open",
        "quota_bucket_opened",
        "bucket_open",
        "bucket_opened",
        "submission_slot_open",
        "submission_slot_opened",
        "slot_open",
        "slot_opened",
        "slot_reopened",
        "cap_reset",
        "weekly_cap_reset",
        "daily_slot_reopened",
        "trial_pool_slot",
        "trial_pool_slot_open",
        "trial_pool_slot_opened",
    }
)
_TELEGRAM_GENERIC_ERROR_RE = re.compile(
    r"\b(?:http\s*[45]\d\d|traceback|jsondecodeerror|"
    r"internal\s+server\s+error|connection\s+(?:refused|reset|timed\s+out)|"
    r"timed\s+out|timeout|rate[\s-]?limit(?:ed)?|exit\s+code\s+\d+|"
    r"unhandled\s+exception|raw\s+json|invalid\s+json|403\s+forbidden)\b",
    re.IGNORECASE,
)
_TELEGRAM_LOGIN_2FA_RE = re.compile(
    r"\b(?:2fa|two[\s_-]?factor(?:\s+auth(?:entication)?)?|"
    r"multi[\s_-]?factor|mfa|totp|authenticator(?:\s+app)?|"
    r"login|log[\s_-]?in|sign[\s_-]?in|signin|signed[\s_-]?out|"
    r"re[\s_-]?auth(?:enticate|entication)?|"
    r"session\s+(?:is\s+)?(?:expired|invalid|missing|required|"
    r"not\s+signed\s+in|timed\s+out)|"
    r"captcha|turnstile|verify\s+you\s+are\s+human|"
    r"human\s+(?:verification|gate|challenge|check)|"
    r"verification\s+(?:required|needed|code)|"
    r"authentication\s+(?:required|expired|needed)|"
    r"auth(?:entication)?\s+code|one[\s_-]?time\s+(?:code|password)|"
    r"security\s+code)\b",
    re.IGNORECASE,
)
_TELEGRAM_UNPLANNED_RESET_RE = re.compile(
    r"\b(?:unplanned|unexpected|surprise|anomalous)\s+"
    r"(?:(?:usage|quota)\s+)?(?:full\s+)?resets?\b"
    r"|\b(?:full\s+)?usage\s+resets?\s+anomal(?:y|ies)\b"
    r"|\bresets?\s+anomal(?:y|ies)\b"
    r"|\bfull\s+usage\s+resets?\b",
    re.IGNORECASE,
)
_TELEGRAM_QUOTA_OPEN_RE = re.compile(
    r"\bquota\s+bucket\s+(?:opened|open|reopened|available|unlocked|"
    r"now\s+open)\b"
    r"|\bbucket\s+(?:opened|open|reopened|available|unlocked)\b"
    r"|\bsubmission\s+slot\s+(?:opened|open|reopened|available|unlocked)\b"
    r"|\b(?:daily\s+|weekly\s+|monthly\s+)?slot\s+"
    r"(?:opened|open|reopened|unlocked|now\s+open)\b"
    r"|\bcap\s+(?:reset|opened|reopened|lifted|raised|unlocked)\b"
    r"|\btrial\s+pool\s+slot\b"
    r"|\bopened\s+(?:up\s+)?for\s+submissions?\b",
    re.IGNORECASE,
)


def default_state_dir() -> Path:
    env = os.environ.get("ASSISTANT_STATE_DIR")
    if env:
        return Path(env)
    return Path(STATE_DIR)


def store_path(
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
) -> Path:
    if state_file is not None:
        return Path(state_file)
    env_file = os.environ.get("ATTENTION_STATE_FILE")
    if env_file and state_dir is None:
        return Path(env_file)
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    return base / STATE_FILE


def _as_datetime(value: Any = None) -> datetime:
    if value is None:
        return utc_now()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc)
    parsed = parse_datetime(str(value))
    return parsed.astimezone(timezone.utc) if parsed is not None else utc_now()


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def normalize_category(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return "Updates"
    key = text.lower()
    return _CATEGORY_ALIASES.get(key, text[:60])


def normalize_severity(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "normal"
    return _SEVERITY_ALIASES.get(text, "normal")


def normalize_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if not lowered.startswith(("http://", "https://")):
        return ""
    if any(ch.isspace() for ch in text):
        return ""
    return text


def _clean_portal_label(value: Any) -> str:
    if isinstance(value, dict):
        value = (
            value.get("name")
            or value.get("label")
            or value.get("title")
            or value.get("id")
            or value.get("portal")
            or ""
        )
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:80]


def _coerce_expires_at(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return _iso(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _iso(datetime.fromtimestamp(float(value), timezone.utc))
    parsed = parse_datetime(str(value))
    if parsed is None:
        raise ValueError(f"invalid expires_at: {value!r}")
    return _iso(parsed)


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "urgent", "critical"}:
        return True
    if text in {"0", "false", "no", "off", "normal", "info"}:
        return False
    return default


def is_routine_quota_reset_text(text: Any) -> bool:
    """Return True for routine quota/usage rolling-window reset notices."""
    if not isinstance(text, str):
        return False
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 800 or "?" in cleaned:
        return False
    guard_text = _EMAIL_IN_TEXT_RE.sub(" ", cleaned)
    if _QUOTA_RESET_ACTION_RE.search(guard_text):
        return False
    lines: list[str] = []
    for raw_line in re.split(r"[\r\n]+", cleaned):
        line = re.sub(r"^[^\w]+", "", raw_line, flags=re.UNICODE).strip()
        if not line or re.match(r"^updated\b", line, re.IGNORECASE):
            continue
        lines.append(line)
    if not lines:
        return False
    return all(
        _QUOTA_RESET_HEADLINE_RE.fullmatch(line)
        or _NEXT_RESET_LINE_RE.fullmatch(line)
        or _QUOTA_WINDOW_RESET_RE.fullmatch(line)
        for line in lines
    )


def is_routine_status_text(text: Any) -> bool:
    """Return True for short non-actionable all-clear/status chatter."""
    if not isinstance(text, str):
        return False
    cleaned = text.strip()
    if not cleaned:
        return False
    if is_proactive_job_failure_text(cleaned):
        return True
    if "?" in cleaned:
        return False
    if is_routine_quota_reset_text(cleaned):
        return True
    if len(cleaned) > 300:
        return False
    lowered = _UPDATED_LINE_RE.sub("", cleaned).strip()
    lowered = lowered.strip(" \t\r\n.—–-:;,.!")
    if not lowered:
        return False
    normalized = re.sub(r"\s+", " ", lowered).strip().lower()
    if any(
        pattern.fullmatch(normalized)
        for pattern in _ROUTINE_STATUS_PATTERNS
    ):
        return True
    parts = [
        re.sub(r"\s+", " ", part).strip()
        for part in re.split(r"[—–;,.]\s*|\s{2,}", normalized)
        if part.strip()
    ]
    if not parts:
        return False
    return all(
        any(pattern.fullmatch(part) for pattern in _ROUTINE_STATUS_PATTERNS)
        for part in parts
    )


def _item_routine_text(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "").strip()
    detail = str(item.get("detail") or "").strip()
    if title and detail:
        return f"{title}\n{detail}"
    return title or detail


def is_proactive_job_failure_text(text: Any) -> bool:
    """Return True for internal proactive-job failure notices."""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    first_line = stripped.splitlines()[0].strip()
    return bool(_PROACTIVE_JOB_FAILURE_RE.match(first_line))


def is_proactive_job_failure_item(item: Any) -> bool:
    """Return True for stored/proactive-job failure attention items."""
    if not isinstance(item, dict):
        return False
    item_id = str(item.get("id") or "").strip()
    if item_id.startswith("proactive-job-"):
        return True
    source = str(item.get("source") or "").strip()
    if source == "proactive:jobs":
        return True
    return bool(
        is_proactive_job_failure_text(item.get("title"))
        or is_proactive_job_failure_text(item.get("detail"))
    )


def is_routine_quota_reset_item(item: Any) -> bool:
    """Return True for stored/pending routine quota-reset attention items."""
    if not isinstance(item, dict):
        return False
    if normalize_severity(item.get("severity")) in URGENT_SEVERITIES:
        return False
    category = normalize_category(item.get("category"))
    if category in {
        "Approvals / Bounty",
        "Logins / Human Gates",
        "Decisions / Blockers",
    }:
        return False
    text = _item_routine_text(item)
    return bool(text) and is_routine_quota_reset_text(text)


def is_routine_quota_reset_timer_item(item: Any) -> bool:
    """Strictly detect routine scheduled quota-reset/countdown notices.

    Unlike :func:`is_routine_quota_reset_item` this ignores severity and
    category so a routine ``♻️ Quota reset — ...`` timer can never leak into
    the Telegram allowlist just because it was stored as urgent.
    """
    if not isinstance(item, dict):
        return False
    text = _item_routine_text(item)
    if not text:
        return False
    if is_routine_quota_reset_text(text):
        return True
    title = str(item.get("title") or "").strip()
    if not title:
        return False
    first_line = next(
        (line.strip() for line in title.splitlines() if line.strip()), ""
    )
    cleaned = re.sub(r"^[^\w]+", "", first_line, flags=re.UNICODE).strip()
    if not cleaned:
        return False
    guard_text = _EMAIL_IN_TEXT_RE.sub(" ", cleaned)
    if _QUOTA_RESET_ACTION_RE.search(guard_text):
        return False
    return bool(
        _QUOTA_RESET_HEADLINE_RE.fullmatch(cleaned)
        or _NEXT_RESET_LINE_RE.fullmatch(cleaned)
    )


def _normalized_kind_text(item: dict[str, Any]) -> str:
    """Collect normalized kind/category/source tokens for allowlist checks."""
    parts: list[str] = []
    for key in ("kind", "type", "subtype", "category", "source", "id", "name"):
        value = item.get(key)
        if value:
            parts.append(str(value))
    metadata = item.get("metadata")
    if isinstance(metadata, dict):
        for key in ("kind", "type", "subtype", "category", "source"):
            value = metadata.get(key)
            if value:
                parts.append(str(value))
    normalized = re.sub(r"[^a-z0-9]+", "_", " ".join(parts).lower())
    return normalized.strip("_")


def _matches_any_kind(normalized: str, allowed: frozenset[str]) -> bool:
    if not normalized:
        return False
    padded = f"_{normalized}_"
    return any(f"_{kind}_" in padded for kind in allowed)


def _normalized_phrase_text(text: Any) -> str:
    raw = str(text or "").lower()
    raw = re.sub(r"[-_]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _is_explicit_login_gate_item(item: dict[str, Any]) -> bool:
    item_id = str(item.get("id") or "").strip().lower()
    source = str(item.get("source") or "").strip().lower()
    if item_id.startswith(
        ("gcp-credits-login-", "portal-login-", "portal-verify-")
    ):
        return True
    if source == "gcp_credits:login" or source.startswith("gcp_credits:login"):
        return True
    return False


def classify_telegram_attention_category(item: Any) -> str | None:
    """Return the strict Telegram attention category for an item.

    Only three owner-facing categories are allowed on the pinned dashboard and
    in Telegram push alerts:

    * ``unplanned_reset`` — unexpected/full usage-reset anomalies
    * ``login_2fa`` — time-sensitive 2FA/login/re-auth/CAPTCHA gates
    * ``quota_bucket_open`` — a capped quota bucket opened for submission

    Everything else (bounty approval backlogs, routine scheduled quota-reset
    timers, proactive job failures/raw errors, generic updates) returns
    ``None`` and remains only in ``attention.json`` for the web tracker.
    """
    if not isinstance(item, dict):
        return None
    item_id = str(item.get("id") or "").strip()
    lower_id = item_id.lower()
    category = normalize_category(item.get("category"))
    if lower_id.startswith(BOUNTY_APPROVAL_PREFIX):
        return None
    if category == "Approvals / Bounty":
        return None
    if is_proactive_job_failure_item(item):
        return None

    # Explicit machine-readable kinds win over free-text heuristics, but
    # routine timer notices always stay suppressed (#27).
    kind_text = _normalized_kind_text(item)
    if _matches_any_kind(kind_text, _TELEGRAM_UNPLANNED_KINDS):
        return "unplanned_reset"
    if _matches_any_kind(kind_text, _TELEGRAM_QUOTA_OPEN_KINDS):
        return "quota_bucket_open"
    if is_routine_quota_reset_timer_item(item):
        return None

    text = _item_routine_text(item)
    phrase_text = _normalized_phrase_text(text)
    if _is_explicit_login_gate_item(item):
        return "login_2fa"
    if _TELEGRAM_GENERIC_ERROR_RE.search(text):
        return None
    if _TELEGRAM_UNPLANNED_RESET_RE.search(phrase_text):
        return "unplanned_reset"
    if _TELEGRAM_QUOTA_OPEN_RE.search(phrase_text):
        return "quota_bucket_open"
    if _TELEGRAM_LOGIN_2FA_RE.search(phrase_text):
        return "login_2fa"
    return None


def filter_telegram_attention_items(
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
) -> list[dict[str, Any]]:
    """Return only the dashboard/alert items allowed on Telegram."""
    allowed: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if classify_telegram_attention_category(item) is None:
            continue
        allowed.append(item)
    return allowed


telegram_attention_items = filter_telegram_attention_items


def _empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "updated_at": None,
        "items": {},
        "seeded_sources": [],
    }


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _normalize_loaded_item(key: str, raw: dict[str, Any]) -> dict[str, Any] | None:
    item_id = str(raw.get("id") or key or "").strip()
    if not item_id:
        return None
    severity = normalize_severity(raw.get("severity"))
    expires_at = raw.get("expires_at")
    if expires_at is not None:
        try:
            expires_at = _coerce_expires_at(expires_at)
        except ValueError:
            expires_at = None
    notify_value = raw.get("notify")
    if notify_value is None:
        notify_value = severity in URGENT_SEVERITIES
    item = {
        "id": item_id,
        "category": normalize_category(raw.get("category")),
        "title": str(raw.get("title") or item_id).strip()[:MAX_STORED_TEXT_CHARS],
        "detail": str(raw.get("detail") or "").strip()[:MAX_STORED_TEXT_CHARS],
        "url": normalize_url(raw.get("url")),
        "severity": severity,
        "source": str(raw.get("source") or "external").strip()[:120],
        "updated_at": str(raw.get("updated_at") or "") or None,
        "expires_at": expires_at,
        "notify": _parse_bool(notify_value, severity in URGENT_SEVERITIES),
        "created_at": str(raw.get("created_at") or "") or None,
        "alerted_at": str(raw.get("alerted_at") or "") or None,
        "alerted_fingerprint": str(raw.get("alerted_fingerprint") or "") or None,
    }
    portal = _clean_portal_label(raw.get("portal") or raw.get("portal_name"))
    if portal:
        item["portal"] = portal
    for extra_key in ("kind", "type", "subtype"):
        extra_value = raw.get(extra_key)
        if isinstance(extra_value, str) and extra_value.strip():
            item[extra_key] = extra_value.strip()[:80]
    return item


def _load_state(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_state()
    except (OSError, ValueError) as error:
        log(f"attention: cannot read {path}: {error}")
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    raw_items = raw.get("items")
    items: dict[str, dict[str, Any]] = {}
    if isinstance(raw_items, dict):
        for key, value in raw_items.items():
            if not isinstance(value, dict):
                continue
            item = _normalize_loaded_item(str(key), value)
            if item is not None:
                items[item["id"]] = item
    elif isinstance(raw_items, list):
        for value in raw_items:
            if not isinstance(value, dict):
                continue
            item = _normalize_loaded_item(str(value.get("id") or ""), value)
            if item is not None:
                items[item["id"]] = item
    seeded_sources: list[str] = []
    raw_seeded = raw.get("seeded_sources")
    if isinstance(raw_seeded, list):
        for value in raw_seeded:
            if isinstance(value, str):
                name = value.strip()
                if name and name not in seeded_sources:
                    seeded_sources.append(name)
    return {
        "version": STATE_VERSION,
        "updated_at": (
            raw.get("updated_at")
            if isinstance(raw.get("updated_at"), str)
            else None
        ),
        "items": items,
        "seeded_sources": seeded_sources,
    }


def _save_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_json(path, state)


def _is_expired(item: dict[str, Any], now_dt: datetime) -> bool:
    expires = parse_datetime(item.get("expires_at"))
    if expires is None:
        return False
    return expires.astimezone(timezone.utc) <= now_dt


def _prune_expired_locked(
    state: dict[str, Any], now_dt: datetime
) -> int:
    items = state.get("items")
    if not isinstance(items, dict):
        return 0
    expired = [
        item_id
        for item_id, item in items.items()
        if isinstance(item, dict) and _is_expired(item, now_dt)
    ]
    for item_id in expired:
        items.pop(item_id, None)
    return len(expired)


def _prune_routine_quota_reset_locked(state: dict[str, Any]) -> int:
    items = state.get("items")
    if not isinstance(items, dict):
        return 0
    suppressed = [
        item_id
        for item_id, item in items.items()
        if isinstance(item, dict) and is_routine_quota_reset_item(item)
    ]
    for item_id in suppressed:
        items.pop(item_id, None)
    return len(suppressed)


def _prune_proactive_job_failures_locked(state: dict[str, Any]) -> int:
    items = state.get("items")
    if not isinstance(items, dict):
        return 0
    suppressed = [
        item_id
        for item_id, item in items.items()
        if isinstance(item, dict) and is_proactive_job_failure_item(item)
    ]
    for item_id in suppressed:
        items.pop(item_id, None)
    return len(suppressed)


def _prune_stale_locked(
    state: dict[str, Any], now_dt: datetime
) -> int:
    return (
        _prune_expired_locked(state, now_dt)
        + _prune_routine_quota_reset_locked(state)
        + _prune_proactive_job_failures_locked(state)
    )


def _normalize_item(
    data: dict[str, Any],
    *,
    existing: dict[str, Any] | None,
    now_dt: datetime,
    ttl: float | int | None = None,
) -> dict[str, Any]:
    item_id = str(data.get("id") or "").strip()
    if not item_id:
        raise ValueError("attention item id is required")
    if len(item_id) > 200:
        raise ValueError("attention item id is too long")
    severity = normalize_severity(
        data.get("severity")
        if "severity" in data
        else (existing or {}).get("severity", "normal")
    )
    if "notify" in data and data.get("notify") is not None:
        notify_flag = _parse_bool(data.get("notify"), severity in URGENT_SEVERITIES)
    elif existing is not None:
        notify_flag = _parse_bool(
            existing.get("notify"), severity in URGENT_SEVERITIES
        )
    else:
        notify_flag = severity in URGENT_SEVERITIES

    if "expires_at" in data and data.get("expires_at") not in (None, ""):
        expires_at = _coerce_expires_at(data.get("expires_at"))
    elif ttl is not None:
        seconds = max(1.0, min(float(ttl), float(MAX_TTL_SECONDS)))
        expires_at = _iso(now_dt + timedelta(seconds=seconds))
    elif "expires_at" in data:
        expires_at = None
    elif existing is not None:
        expires_at = existing.get("expires_at")
    else:
        expires_at = None

    detail = str(
        data.get("detail")
        if "detail" in data
        else (existing or {}).get("detail", "")
    ).strip()[:MAX_STORED_TEXT_CHARS]
    title = str(
        data.get("title")
        if "title" in data
        else (existing or {}).get("title", "")
    ).strip()
    if not title:
        first_line = next(
            (line.strip() for line in detail.splitlines() if line.strip()), ""
        )
        title = first_line or item_id
    title = title[:MAX_STORED_TEXT_CHARS]
    url = normalize_url(
        data.get("url")
        if "url" in data
        else (existing or {}).get("url", "")
    )
    category = normalize_category(
        data.get("category")
        if "category" in data
        else (existing or {}).get("category", "Updates")
    )
    source = str(
        data.get("source")
        if "source" in data
        else (existing or {}).get("source", "external")
    ).strip()[:120] or "external"
    item = {
        "id": item_id,
        "category": category,
        "title": title,
        "detail": detail,
        "url": url,
        "severity": severity,
        "source": source,
        "updated_at": _iso(now_dt),
        "expires_at": expires_at,
        "notify": notify_flag,
        "created_at": (
            existing.get("created_at")
            if existing is not None and existing.get("created_at")
            else _iso(now_dt)
        ),
        "alerted_at": (
            existing.get("alerted_at") if existing is not None else None
        ),
        "alerted_fingerprint": (
            existing.get("alerted_fingerprint")
            if existing is not None
            else None
        ),
    }
    raw_portal: Any = None
    if "portal" in data:
        raw_portal = data.get("portal")
    elif "portal_name" in data:
        raw_portal = data.get("portal_name")
    elif existing is not None:
        raw_portal = existing.get("portal") or existing.get("portal_name")
    portal = _clean_portal_label(raw_portal)
    if portal:
        item["portal"] = portal
    for extra_key in ("kind", "type", "subtype"):
        extra_value = (
            data.get(extra_key)
            if extra_key in data
            else (existing or {}).get(extra_key)
        )
        if isinstance(extra_value, str) and extra_value.strip():
            item[extra_key] = extra_value.strip()[:80]
    return item


def _content_key(item: dict[str, Any]) -> tuple[Any, ...]:
    return (
        normalize_category(item.get("category")),
        str(item.get("title") or ""),
        str(item.get("detail") or ""),
        normalize_url(item.get("url")),
        normalize_severity(item.get("severity")),
        str(item.get("source") or ""),
        item.get("expires_at"),
        bool(item.get("notify")),
        str(item.get("portal") or ""),
    )


def item_fingerprint(item: dict[str, Any]) -> str:
    """Stable alert dedupe fingerprint for an attention item.

    Volatile fields such as ``detail`` (for example a changing credit balance),
    ``updated_at`` and ``expires_at`` are intentionally excluded so refreshing
    an active item never causes a duplicate urgent alert.
    """
    payload = {
        "id": str(item.get("id") or ""),
        "category": normalize_category(item.get("category")),
        "title": str(item.get("title") or "").strip(),
        "url": normalize_url(item.get("url")),
        "severity": normalize_severity(item.get("severity")),
        "notify": bool(item.get("notify")),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def upsert_item(
    item: dict[str, Any] | None = None,
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
    ttl: float | int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if item is not None:
        if not isinstance(item, dict):
            raise TypeError("attention item must be a dict")
        data.update(item)
    data.update(fields)
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        removed = _prune_stale_locked(state, now_dt)
        item_id = str(data.get("id") or "").strip()
        existing = state["items"].get(item_id) if item_id else None
        normalized = _normalize_item(
            data, existing=existing, now_dt=now_dt, ttl=ttl
        )
        if is_routine_quota_reset_item(normalized):
            if removed:
                state["updated_at"] = _iso(now_dt)
                _save_state(path, state)
            suppressed = dict(normalized)
            suppressed["suppressed"] = True
            suppressed["reason"] = "routine_status"
            return suppressed
        if is_proactive_job_failure_item(normalized):
            if removed:
                state["updated_at"] = _iso(now_dt)
                _save_state(path, state)
            suppressed = dict(normalized)
            suppressed["suppressed"] = True
            suppressed["reason"] = "internal_proactive_failure"
            return suppressed
        state["items"][normalized["id"]] = normalized
        state["updated_at"] = _iso(now_dt)
        _save_state(path, state)
    return normalized


publish_item = upsert_item
add_item = upsert_item


def get_item(
    item_id: str,
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> dict[str, Any] | None:
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        removed = _prune_stale_locked(state, now_dt)
        if removed:
            state["updated_at"] = _iso(now_dt)
            _save_state(path, state)
        item = state["items"].get(str(item_id))
        return dict(item) if item is not None else None


def _sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    category = normalize_category(item.get("category"))
    try:
        order = CATEGORY_ORDER.index(category)
    except ValueError:
        order = len(CATEGORY_ORDER)
    severity = normalize_severity(item.get("severity"))
    return (
        order,
        category.lower(),
        _SEVERITY_RANK.get(severity, 9),
        str(item.get("title") or "").lower(),
        str(item.get("id") or ""),
    )


def active_items(
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> list[dict[str, Any]]:
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        removed = _prune_stale_locked(state, now_dt)
        if removed:
            state["updated_at"] = _iso(now_dt)
            _save_state(path, state)
        items = [dict(item) for item in state["items"].values()]
    items.sort(key=_sort_key)
    return items


def resolve_item(
    item_id: str,
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> bool:
    target = str(item_id or "").strip()
    if not target:
        return False
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        removed = _prune_stale_locked(state, now_dt)
        removed_item = state["items"].pop(target, None) is not None
        if removed_item or removed:
            state["updated_at"] = _iso(now_dt)
            _save_state(path, state)
    return removed_item


remove_item = resolve_item


def clear_items(
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    source: str | None = None,
    category: str | None = None,
    prefix: str | None = None,
    item_id: str | None = None,
    now: Any = None,
) -> int:
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    source_filter = str(source).strip() if source else ""
    category_filter = normalize_category(category) if category else ""
    prefix_filter = str(prefix or "")
    id_filter = str(item_id or "")
    with _file_lock(path):
        state = _load_state(path)
        _prune_stale_locked(state, now_dt)
        to_remove: list[str] = []
        for key, item in state["items"].items():
            item_source = str(item.get("source") or "")
            if id_filter and item["id"] != id_filter:
                continue
            if source_filter and not (
                item_source == source_filter
                or item_source.startswith(source_filter.rstrip(":") + ":")
            ):
                continue
            if category_filter and normalize_category(item.get("category")) != category_filter:
                continue
            if prefix_filter and not item["id"].startswith(prefix_filter):
                continue
            to_remove.append(key)
        for key in to_remove:
            state["items"].pop(key, None)
        if to_remove or state.get("updated_at") is None:
            state["updated_at"] = _iso(now_dt)
            _save_state(path, state)
    return len(to_remove)


def reconcile_source(
    source: str,
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
    seed_alerts: bool | None = None,
) -> dict[str, int]:
    """Make active items for ``source`` match ``items`` exactly."""
    source_name = str(source or "").strip()
    if not source_name:
        raise ValueError("source is required for reconcile")
    should_seed = (
        source_name == "bug_tracker"
        if seed_alerts is None
        else bool(seed_alerts)
    )
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    prepared: dict[str, dict[str, Any]] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        data = dict(raw)
        data.setdefault("source", source_name)
        item_id = str(data.get("id") or "").strip()
        if not item_id:
            continue
        prepared[item_id] = data
    with _file_lock(path):
        state = _load_state(path)
        _prune_stale_locked(state, now_dt)
        seeded_sources = list(state.get("seeded_sources") or [])
        first_seed = should_seed and source_name not in seeded_sources
        existing_source = {
            item_id: item
            for item_id, item in state["items"].items()
            if str(item.get("source") or "") == source_name
        }
        removed_ids = [
            item_id
            for item_id in existing_source
            if item_id not in prepared
        ]
        for item_id in removed_ids:
            state["items"].pop(item_id, None)
        added = 0
        updated = 0
        seeded_items = 0
        suppressed_items = 0
        for item_id, data in prepared.items():
            existing = state["items"].get(item_id)
            normalized = _normalize_item(
                data, existing=existing, now_dt=now_dt
            )
            if is_routine_quota_reset_item(normalized):
                state["items"].pop(item_id, None)
                suppressed_items += 1
                continue
            if is_proactive_job_failure_item(normalized):
                state["items"].pop(item_id, None)
                suppressed_items += 1
                continue
            if first_seed:
                fingerprint = item_fingerprint(normalized)
                already_alerted = (
                    existing is not None
                    and existing.get("alerted_fingerprint") == fingerprint
                    and bool(existing.get("alerted_at"))
                )
                normalized["alerted_fingerprint"] = fingerprint
                if already_alerted:
                    normalized["alerted_at"] = existing.get("alerted_at")
                else:
                    normalized["alerted_at"] = _iso(now_dt)
                    seeded_items += 1
            if existing is None:
                added += 1
            elif _content_key(existing) != _content_key(normalized):
                updated += 1
            state["items"][item_id] = normalized
        if first_seed and source_name not in seeded_sources:
            seeded_sources.append(source_name)
            state["seeded_sources"] = seeded_sources
        state["updated_at"] = _iso(now_dt)
        _save_state(path, state)
        active_total = len(state["items"])
    return {
        "added": added,
        "updated": updated,
        "removed": len(removed_ids),
        "count": len(prepared) - suppressed_items,
        "suppressed": suppressed_items,
        "active_total": active_total,
        "seeded": seeded_items,
        "baseline_seeded": 1 if first_seed else 0,
    }


def mark_alerted(
    item_id: str,
    fingerprint: str | None = None,
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> bool:
    target = str(item_id or "").strip()
    if not target:
        return False
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        _prune_stale_locked(state, now_dt)
        item = state["items"].get(target)
        if item is None:
            return False
        item["alerted_fingerprint"] = str(
            fingerprint or item_fingerprint(item)
        )
        item["alerted_at"] = _iso(now_dt)
        item["updated_at"] = _iso(now_dt)
        state["updated_at"] = _iso(now_dt)
        _save_state(path, state)
    return True


def pending_alert_items(
    items: list[dict[str, Any]] | None = None,
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> list[dict[str, Any]]:
    if items is None:
        items = active_items(state_dir=state_dir, state_file=state_file, now=now)
    pending = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if is_routine_quota_reset_item(item):
            continue
        if is_proactive_job_failure_item(item):
            continue
        if not _parse_bool(item.get("notify"), False):
            continue
        if normalize_severity(item.get("severity")) not in URGENT_SEVERITIES:
            continue
        if item.get("alerted_fingerprint") == item_fingerprint(item):
            continue
        pending.append(dict(item))
    pending.sort(
        key=lambda item: (
            _SEVERITY_RANK.get(normalize_severity(item.get("severity")), 9),
            _sort_key(item),
        )
    )
    return pending


def prune_expired(
    *,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
) -> int:
    path = store_path(state_dir, state_file)
    now_dt = _as_datetime(now)
    with _file_lock(path):
        state = _load_state(path)
        removed = _prune_stale_locked(state, now_dt)
        if removed:
            state["updated_at"] = _iso(now_dt)
            _save_state(path, state)
    return removed


# -- rendering ---------------------------------------------------------------


def utf16_len(text: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def html_to_plain_text(html_text: str) -> str:
    without_tags = re.sub(
        r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^>]*)?>", "", html_text or ""
    )
    return html.unescape(without_tags)


def _truncate_raw(value: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def resolve_tracker_public_url(configured: Any = None) -> str:
    """Resolve the public tracker URL used in dashboard summary links."""
    candidates = [configured, os.environ.get("ATTENTION_TRACKER_PUBLIC_URL")]
    for candidate in candidates:
        raw = str(candidate or "").strip()
        if raw and "://" not in raw and not raw.startswith("//"):
            raw = "https://" + raw
        url = normalize_url(raw)
        if url:
            return url.rstrip("/")
    raw_board = str(os.environ.get("ATTENTION_TRACKER_URL") or "").strip()
    if raw_board:
        raw_board = raw_board.rstrip("/")
        if raw_board.endswith("/api/board"):
            raw_board = raw_board[: -len("/api/board")]
        if "://" not in raw_board and not raw_board.startswith("//"):
            raw_board = "https://" + raw_board
        url = normalize_url(raw_board)
        if url and "svc.cluster.local" not in url:
            return url.rstrip("/")
    return DEFAULT_TRACKER_PUBLIC_URL.rstrip("/")


def _is_bounty_approval_item(item: dict[str, Any]) -> bool:
    return str(item.get("id") or "").startswith(BOUNTY_APPROVAL_PREFIX)


_PORTAL_NOISE_RE = re.compile(
    r"^(?:\$|est(?:imated)?\b|\d+(?:\.\d+)?\s*%|\bchance\b|\bweak\b|"
    r"\bapproval needed\b)",
    re.IGNORECASE,
)


def _item_portal_name(item: dict[str, Any]) -> str:
    """Best-effort display portal name for a ``bounty-approval-*`` item."""
    for key in ("portal_name", "portal", "site", "platform", "program"):
        if key in item:
            name = _clean_portal_label(item.get(key))
            if name:
                return name
    metadata = item.get("metadata")
    if isinstance(metadata, dict):
        for key in ("portal_name", "portal", "site", "platform", "program"):
            if key in metadata:
                name = _clean_portal_label(metadata.get(key))
                if name:
                    return name
    detail = str(item.get("detail") or "").strip()
    if detail:
        for segment in re.split(r"\s*(?:·|\||;|\n)\s*", detail):
            name = _clean_portal_label(segment)
            name = re.sub(
                r"^(?:portal|site|platform)\s*:\s*", "", name, flags=re.IGNORECASE
            ).strip()
            if name and not _PORTAL_NOISE_RE.match(name):
                return name
    title = str(item.get("title") or "").strip()
    if title:
        match = re.search(
            r"\b(?:portal|site|platform)\s*:\s*([^·|—–\n]+)",
            title,
            re.IGNORECASE,
        )
        if match:
            name = _clean_portal_label(match.group(1))
            if name and not _PORTAL_NOISE_RE.match(name):
                return name
        match = re.match(r"^\[([^\]\n]{1,60})\]", title)
        if match:
            name = _clean_portal_label(match.group(1))
            if name and not _PORTAL_NOISE_RE.match(name):
                return name
        match = re.match(r"^([^:\n]{2,40}):\s+\S", title)
        if match:
            name = _clean_portal_label(match.group(1))
            if (
                name
                and not _PORTAL_NOISE_RE.match(name)
                and not re.search(r"[#\d]", name)
                and len(name.split()) <= 3
                and name.lower()
                not in {
                    "approval needed",
                    "bounty",
                    "urgent",
                    "warning",
                    "sign in",
                    "verify",
                }
            ):
                return name
        match = re.match(
            r"^Bounty\s*#?\d+\s*[:\-—–]\s*([^·|\n]{1,60})$",
            title,
            re.IGNORECASE,
        )
        if match:
            name = _clean_portal_label(match.group(1))
            if name and not _PORTAL_NOISE_RE.match(name):
                return name
        match = re.search(r"\(([^()]{1,60})\)\s*$", title)
        if match:
            name = _clean_portal_label(match.group(1))
            if name and not _PORTAL_NOISE_RE.match(name):
                return name
        for separator in (r"\s+[—–]\s+", r"\s+[·|]\s+", r"\s+-\s+"):
            parts = re.split(separator, title)
            if len(parts) > 1:
                candidates = [
                    _clean_portal_label(part) for part in parts
                ]
                valid = [
                    name
                    for name in candidates
                    if name
                    and not _PORTAL_NOISE_RE.match(name)
                    and not name.lower().startswith("approval needed")
                ]
                if valid:
                    return valid[-1]
    item_id = str(item.get("id") or "")
    if item_id.startswith(BOUNTY_APPROVAL_PREFIX):
        suffix = item_id[len(BOUNTY_APPROVAL_PREFIX) :].strip("-_ ")
        suffix = re.sub(r"[-_ ]?\d+$", "", suffix).strip("-_ ")
        if suffix and not suffix.isdigit():
            name = _clean_portal_label(
                suffix.replace("_", " ").replace("-", " ")
            )
            if name and not _PORTAL_NOISE_RE.match(name):
                return " ".join(
                    part.capitalize() for part in name.split()
                )
    return "Other"


def _render_bounty_summary(
    items: list[dict[str, Any]],
    *,
    url_limit: int,
    tracker_url: str,
) -> str:
    total = len(items)
    counts: dict[str, int] = {}
    for item in items:
        portal = _item_portal_name(item)
        counts[portal] = counts.get(portal, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (pair[0].lower(), pair[0]))
    breakdown = ", ".join(
        f"{html.escape(name, quote=False)} {count}"
        for name, count in ordered
    )
    noun = "bounty approval" if total == 1 else "bounty approvals"
    line = f"• <b>{total} {noun}</b> ready"
    if breakdown:
        line += f" — {breakdown}"
    url = normalize_url(tracker_url)
    if url and url_limit > 0 and len(url) <= url_limit:
        line += (
            f' · <a href="{html.escape(url, quote=True)}">Open tracker</a>'
        )
    return line


def _render_item(
    item: dict[str, Any],
    *,
    title_limit: int,
    detail_limit: int,
    url_limit: int,
    tracker_public_url: str | None = None,
) -> str:
    title = html.escape(
        _truncate_raw(item.get("title") or item.get("id") or "Item", title_limit),
        quote=False,
    )
    severity = normalize_severity(item.get("severity"))
    label = _SEVERITY_LABELS.get(severity, "")
    detail_raw = _truncate_raw(item.get("detail"), detail_limit) if detail_limit > 0 else ""
    detail = html.escape(detail_raw, quote=False) if detail_raw else ""
    parts: list[str] = []
    if label:
        parts.append(label)
    if detail:
        parts.append(detail)
    url = resolve_item_target_url(
        item, tracker_public_url=tracker_public_url
    )
    if url and url_limit > 0 and len(url) <= url_limit:
        category_key = classify_telegram_attention_category(item)
        link_label = "Sign in" if category_key == "login_2fa" else "Open"
        parts.append(
            f'<a href="{html.escape(url, quote=True)}">{link_label}</a>'
        )
    line = f"• <b>{title}</b>"
    if parts:
        line += "\n  " + " · ".join(parts)
    return line


def _normalize_credit_lines(
    credit_lines: Any, *, line_limit: int = MAX_CREDIT_LINE_CHARS
) -> list[str]:
    if not isinstance(credit_lines, (list, tuple)):
        return []
    lines: list[str] = []
    for raw in credit_lines:
        if len(lines) >= MAX_CREDIT_LINES:
            break
        line = _truncate_raw(raw, line_limit)
        if line:
            lines.append(line)
    return lines


def _render_credit_block(
    credit_lines: Any, *, line_limit: int = MAX_CREDIT_LINE_CHARS
) -> str:
    lines = _normalize_credit_lines(credit_lines, line_limit=line_limit)
    if not lines:
        return ""
    block = [f"<b>{html.escape(CREDIT_BURN_HEADER, quote=False)}</b>"]
    block.extend(f"• {html.escape(line, quote=False)}" for line in lines)
    return "\n".join(block)


def _compose_dashboard(
    ordered_items: list[dict[str, Any]],
    *,
    title_limit: int,
    detail_limit: int,
    url_limit: int,
    marker: str = "",
    tracker_public_url: str | None = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    credit_block = _render_credit_block(credit_lines)
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in ordered_items:
        category_key = classify_telegram_attention_category(item)
        if category_key is None:
            continue
        groups.setdefault(category_key, []).append(item)
    total = sum(len(group) for group in groups.values())
    if total == 0:
        quiet = QUIET_MESSAGE if not marker else marker
        if not credit_block:
            return quiet
        return quiet + "\n\n" + credit_block
    blocks = [
        f"<b>{DASHBOARD_HEADER}</b> · {total} item"
        f"{'s' if total != 1 else ''}"
    ]
    for category_key in TELEGRAM_ATTENTION_CATEGORIES:
        group_items = groups.get(category_key)
        if not group_items:
            continue
        label = TELEGRAM_ATTENTION_LABELS[category_key]
        lines = [
            f"<b>{html.escape(label, quote=False)} "
            f"({len(group_items)})</b>"
        ]
        lines.extend(
            _render_item(
                item,
                title_limit=title_limit,
                detail_limit=detail_limit,
                url_limit=url_limit,
                tracker_public_url=tracker_public_url,
            )
            for item in group_items
        )
        blocks.append("\n".join(lines))
    if marker:
        blocks.append(html.escape(marker, quote=False))
    if credit_block:
        blocks.append(credit_block)
    return "\n\n".join(blocks)


def _ordered_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("id")
        and not is_routine_quota_reset_item(item)
        and not is_proactive_job_failure_item(item)
    ]
    return sorted(valid, key=_sort_key)


def _ordered_telegram_items(
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    valid = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("id")
        and classify_telegram_attention_category(item) is not None
    ]
    rank = {
        key: index
        for index, key in enumerate(TELEGRAM_ATTENTION_CATEGORIES)
    }
    return sorted(
        valid,
        key=lambda item: (
            rank.get(classify_telegram_attention_category(item), 9),
            _sort_key(item),
        ),
    )


def render_dashboard_body(
    items: list[dict[str, Any]],
    *,
    max_chars: int = DASHBOARD_MAX_CHARS - TIMESTAMP_RESERVE,
    tracker_public_url: str | None = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    ordered = _ordered_telegram_items(items)
    normalized_credit_lines = _normalize_credit_lines(credit_lines)
    if not ordered:
        if normalized_credit_lines:
            body = _compose_dashboard(
                [],
                title_limit=MAX_TITLE_CHARS,
                detail_limit=MAX_DETAIL_CHARS,
                url_limit=MAX_URL_CHARS,
                tracker_public_url=tracker_public_url,
                credit_lines=normalized_credit_lines,
            )
            if utf16_len(body) <= max_chars:
                return body
            for line_limit in (160, 120, 80, 50, 30):
                candidate = _compose_dashboard(
                    [],
                    title_limit=MAX_TITLE_CHARS,
                    detail_limit=MAX_DETAIL_CHARS,
                    url_limit=MAX_URL_CHARS,
                    tracker_public_url=tracker_public_url,
                    credit_lines=_normalize_credit_lines(
                        credit_lines, line_limit=line_limit
                    ),
                )
                if utf16_len(candidate) <= max_chars:
                    return candidate
        return QUIET_MESSAGE
    limits = (
        (MAX_TITLE_CHARS, MAX_DETAIL_CHARS, MAX_URL_CHARS),
        (120, 160, 320),
        (90, 110, 220),
        (70, 80, 140),
        (50, 60, 100),
    )
    for title_limit, detail_limit, url_limit in limits:
        body = _compose_dashboard(
            ordered,
            title_limit=title_limit,
            detail_limit=detail_limit,
            url_limit=url_limit,
            tracker_public_url=tracker_public_url,
            credit_lines=normalized_credit_lines,
        )
        if utf16_len(body) <= max_chars:
            return body
    total = len(ordered)
    for keep in range(total - 1, 0, -1):
        omitted = total - keep
        marker = f"…and {omitted} more item{'s' if omitted != 1 else ''}"
        body = _compose_dashboard(
            ordered[:keep],
            title_limit=50,
            detail_limit=60,
            url_limit=100,
            marker=marker,
            tracker_public_url=tracker_public_url,
            credit_lines=normalized_credit_lines,
        )
        if utf16_len(body) <= max_chars:
            return body
    for title_limit, detail_limit, url_limit in (
        (50, 60, 100),
        (40, 40, 80),
        (30, 20, 0),
        (20, 0, 0),
    ):
        body = _compose_dashboard(
            [ordered[0]],
            title_limit=title_limit,
            detail_limit=detail_limit,
            url_limit=url_limit,
            tracker_public_url=tracker_public_url,
            credit_lines=normalized_credit_lines,
        )
        if utf16_len(body) <= max_chars:
            return body
    if normalized_credit_lines:
        for title_limit, detail_limit, url_limit in (
            (30, 20, 0),
            (20, 0, 0),
        ):
            body = _compose_dashboard(
                [ordered[0]],
                title_limit=title_limit,
                detail_limit=detail_limit,
                url_limit=url_limit,
                tracker_public_url=tracker_public_url,
            )
            if utf16_len(body) <= max_chars:
                return body
    fallback = f"<b>{DASHBOARD_HEADER}</b> · {total} item{'s' if total != 1 else ''}"
    return fallback[: max(1, max_chars)]


def dashboard_content_hash(
    items: list[dict[str, Any]],
    *,
    max_chars: int = DASHBOARD_MAX_CHARS,
    tracker_public_url: str | None = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    body = render_dashboard_body(
        items,
        max_chars=max(32, max_chars - TIMESTAMP_RESERVE),
        tracker_public_url=tracker_public_url,
        credit_lines=credit_lines,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


content_hash = dashboard_content_hash


def format_updated_timestamp(now: Any = None) -> str:
    moment = _as_datetime(now).astimezone(timezone.utc)
    return f"Updated {moment:%Y-%m-%d %H:%M} UTC"


def render_dashboard_html(
    items: list[dict[str, Any]],
    *,
    now: Any = None,
    max_chars: int = DASHBOARD_MAX_CHARS,
    tracker_public_url: str | None = None,
    notice: Any = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    notice_text = _truncate_raw(notice, 220) if notice else ""
    notice_footer = (
        f"<i>{html.escape(notice_text, quote=False)}</i>\n"
        if notice_text
        else ""
    )
    reserve = TIMESTAMP_RESERVE + utf16_len(notice_footer)
    body_limit = max(32, max_chars - reserve)
    body = render_dashboard_body(
        items,
        max_chars=body_limit,
        tracker_public_url=tracker_public_url,
        credit_lines=credit_lines,
    )
    stamp = html.escape(format_updated_timestamp(now), quote=False)
    footer = f"{notice_footer}<i>{stamp}</i>"
    separator = "\n" if body == QUIET_MESSAGE else "\n\n"
    rendered = body + separator + footer
    if utf16_len(rendered) > max_chars:
        body = render_dashboard_body(
            items,
            max_chars=max(32, body_limit - 32),
            tracker_public_url=tracker_public_url,
            credit_lines=credit_lines,
        )
        separator = "\n" if body == QUIET_MESSAGE else "\n\n"
        rendered = body + separator + footer
    if notice_text and utf16_len(rendered) > max_chars:
        stamp_footer = f"<i>{stamp}</i>"
        available = (
            max_chars
            - utf16_len(rendered)
            + utf16_len(notice_footer)
        )
        if available > 8:
            short_notice = _truncate_raw(
                notice_text, max(1, available - 8)
            )
            footer = (
                f"<i>{html.escape(short_notice, quote=False)}</i>\n"
                f"{stamp_footer}"
            )
        else:
            footer = stamp_footer
        rendered = body + separator + footer
    return rendered


def render_dashboard_text(
    items: list[dict[str, Any]],
    *,
    now: Any = None,
    tracker_public_url: str | None = None,
    notice: Any = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
) -> str:
    return html_to_plain_text(
        render_dashboard_html(
            items,
            now=now,
            tracker_public_url=tracker_public_url,
            notice=notice,
            credit_lines=credit_lines,
        )
    )


def render_alert_html(
    item: dict[str, Any],
    *,
    max_chars: int = 1000,
    tracker_public_url: str | None = None,
) -> str:
    severity = normalize_severity(item.get("severity"))
    label = _SEVERITY_LABELS.get(severity, "Attention") or "Attention"
    title = html.escape(
        _truncate_raw(item.get("title") or "Needs attention", 180),
        quote=False,
    )
    lines = [f"<b>{label}: {title}</b>"]
    detail = _truncate_raw(item.get("detail"), 600)
    if detail:
        lines.append(html.escape(detail, quote=False))
    url = resolve_item_target_url(
        item, tracker_public_url=tracker_public_url
    )
    if url and len(url) <= 800:
        category_key = classify_telegram_attention_category(item)
        link_label = "Sign in" if category_key == "login_2fa" else "Open"
        lines.append(
            f'<a href="{html.escape(url, quote=True)}">{link_label}</a>'
        )
    rendered = "\n".join(lines)
    if utf16_len(rendered) > max_chars:
        lines = [
            f"<b>{label}: "
            f"{html.escape(_truncate_raw(item.get('title'), 120), quote=False)}</b>"
        ]
        rendered = "\n".join(lines)
    return rendered


# -- per-item dashboard cards ----------------------------------------------


_CARD_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_CARD_BILLING_RE = re.compile(
    r"\b[A-Za-z0-9]{6}-[A-Za-z0-9]{6}-[A-Za-z0-9]{6}\b"
)
_CARD_THREAD_RE = re.compile(r"\bthread:[A-Za-z0-9:_-]{4,}\b")
_CARD_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr|sk|xox[baprs])[-_][A-Za-z0-9_-]{12,}\b"
)
_CARD_LOGIN_RE = re.compile(
    r"\b(?:login|log\s+in|sign\s+in|signin|session|expired|re-?auth|"
    r"verify|verification)\b",
    re.IGNORECASE,
)


def redact_card_text(value: Any) -> str:
    """Redact likely secrets/PII before rendering a Telegram card."""
    text = str(value or "")
    text = _CARD_EMAIL_RE.sub("[email redacted]", text)
    text = _CARD_BILLING_RE.sub("[billing redacted]", text)
    text = _CARD_THREAD_RE.sub("thread:[redacted]", text)
    text = _CARD_TOKEN_RE.sub("[redacted]", text)
    return text


def item_callback_token(item_id: Any) -> str:
    """Return a short, deterministic callback token for an item id."""
    raw = str(item_id or "").strip()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:CARD_TOKEN_LENGTH]


def item_done_callback_data(item_id: Any) -> str:
    return f"{CARD_DISMISS_PREFIX}{item_callback_token(item_id)}"


def callback_data_bytes(value: Any) -> int:
    return len(str(value or "").encode("utf-8"))


def _is_login_gate_card(item: dict[str, Any]) -> bool:
    if normalize_category(item.get("category")) == "Logins / Human Gates":
        return True
    haystack = f"{item.get('title') or ''} {item.get('detail') or ''}"
    return bool(_CARD_LOGIN_RE.search(haystack))


def item_action_label(item: dict[str, Any]) -> str:
    """Pick a concise action button label for an attention item card."""
    if _is_login_gate_card(item):
        return "Done"
    category = normalize_category(item.get("category"))
    if category in {
        "Decisions / Blockers",
        "Reminders / Calendar",
        "Approvals / Bounty",
    }:
        return "Done"
    return "Dismiss"


def dashboard_card_hash(
    html_text: str, reply_markup: dict[str, Any] | None = None
) -> str:
    """Hash card text together with its inline keyboard markup."""
    payload = {
        "html": str(html_text or ""),
        "reply_markup": reply_markup if isinstance(reply_markup, dict) else None,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def dismissal_fingerprint(item: dict[str, Any]) -> str:
    """Content fingerprint for a dismissed item.

    Unlike the alert dedupe fingerprint, this includes ``detail`` so a
    live-synced item that changes (balance, error text, portal state, ...)
    becomes visible again instead of staying hidden forever.
    """
    payload = {
        "id": str(item.get("id") or ""),
        "category": normalize_category(item.get("category")),
        "title": str(item.get("title") or "").strip(),
        "detail": str(item.get("detail") or "").strip(),
        "url": normalize_url(item.get("url")),
        "severity": normalize_severity(item.get("severity")),
        "source": str(item.get("source") or "").strip(),
        "expires_at": item.get("expires_at"),
        "notify": bool(item.get("notify")),
        "portal": str(item.get("portal") or "").strip(),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def _render_status_card(
    ordered_items: list[dict[str, Any]],
    *,
    now: Any = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
    notice: Any = None,
) -> dict[str, Any]:
    total = len(ordered_items)

    def build_body(line_limit: int) -> str:
        if total == 0:
            body = QUIET_MESSAGE
        else:
            body = (
                f"<b>{html.escape(DASHBOARD_HEADER, quote=False)}</b> · "
                f"{total} item{'s' if total != 1 else ''}"
            )
        credit_block = _render_credit_block(
            credit_lines, line_limit=line_limit
        )
        if credit_block:
            body += "\n\n" + credit_block
        return body

    stable_body = build_body(MAX_CREDIT_LINE_CHARS)
    body_budget = DASHBOARD_MAX_CHARS - 400
    if utf16_len(stable_body) > body_budget:
        for line_limit in (160, 120, 80, 50, 30):
            candidate = build_body(line_limit)
            if utf16_len(candidate) <= body_budget:
                stable_body = candidate
                break
    reply_markup = {
        "inline_keyboard": [
            [{"text": "Refresh", "callback_data": CARD_REFRESH_CALLBACK}]
        ]
    }
    notice_text = (
        _truncate_raw(redact_card_text(notice), 220) if notice else ""
    )
    stamp = html.escape(format_updated_timestamp(now), quote=False)
    parts = [stable_body]
    if notice_text:
        parts.append(
            f"<i>{html.escape(notice_text, quote=False)}</i>"
        )
    parts.append(f"<i>{stamp}</i>")
    full_html = "\n\n".join(parts)
    if utf16_len(full_html) > DASHBOARD_MAX_CHARS:
        full_html = stable_body + f"\n\n<i>{stamp}</i>"
    if utf16_len(full_html) > DASHBOARD_MAX_CHARS:
        full_html = full_html[:DASHBOARD_MAX_CHARS]
    return {
        "key": CARD_STATUS_KEY,
        "kind": CARD_STATUS_KEY,
        "item_id": None,
        "token": None,
        "html": full_html,
        "content_hash": dashboard_card_hash(stable_body, reply_markup),
        "reply_markup": reply_markup,
    }


def _bounty_breakdown_fragment(
    name: str, count: int, *, limit: int | None = None
) -> str:
    label = redact_card_text(name)
    if limit is not None:
        label = _truncate_raw(label, limit)
    return f"{html.escape(label, quote=False)} {count}"


def _condense_bounty_breakdown(
    counts: dict[str, int], *, max_chars: int
) -> str:
    """Fit a top-portal breakdown plus ``+N more`` within ``max_chars``."""
    if max_chars <= 0 or not counts:
        return ""
    ordered = sorted(
        counts.items(),
        key=lambda pair: (-int(pair[1]), pair[0].lower(), pair[0]),
    )
    total = len(ordered)
    fragments = [
        _bounty_breakdown_fragment(
            name, count, limit=BOUNTY_CONDENSED_NAME_LIMIT
        )
        for name, count in ordered
    ]
    chosen: list[str] = []
    limit = min(total, MAX_BOUNTY_BREAKDOWN_PORTALS)
    for index in range(limit):
        remaining = total - (index + 1)
        trial = " · ".join(chosen + [fragments[index]])
        if remaining > 0:
            trial += f" · +{remaining} more"
        if utf16_len(trial) > max_chars:
            break
        chosen.append(fragments[index])
    remaining = total - len(chosen)
    if remaining <= 0:
        return " · ".join(chosen)
    candidate = (
        " · ".join(chosen) + f" · +{remaining} more"
        if chosen
        else f"+{remaining} more"
    )
    while chosen and utf16_len(candidate) > max_chars:
        chosen.pop()
        remaining = total - len(chosen)
        candidate = (
            " · ".join(chosen) + f" · +{remaining} more"
            if chosen
            else f"+{remaining} more"
        )
    return candidate if utf16_len(candidate) <= max_chars else ""


def _render_bounty_card(
    bounty_items: list[dict[str, Any]],
    *,
    tracker_public_url: str | None = None,
) -> dict[str, Any]:
    total = len(bounty_items)
    counts: dict[str, int] = {}
    for item in bounty_items:
        portal = _item_portal_name(item)
        counts[portal] = counts.get(portal, 0) + 1
    ordered = sorted(
        counts.items(), key=lambda pair: (pair[0].lower(), pair[0])
    )
    breakdown = " · ".join(
        _bounty_breakdown_fragment(name, count)
        for name, count in ordered
    )
    noun = "bounty approval" if total == 1 else "bounty approvals"
    header = f"<b>{total} {noun} ready</b>"
    if (
        breakdown
        and utf16_len(header + "\n" + breakdown) <= DASHBOARD_MAX_CHARS
    ):
        text = header + "\n" + breakdown
    elif breakdown:
        condensed = _condense_bounty_breakdown(
            counts,
            max_chars=DASHBOARD_MAX_CHARS - utf16_len(header) - 1,
        )
        text = header + "\n" + condensed if condensed else header
    else:
        text = header
    if utf16_len(text) > DASHBOARD_MAX_CHARS:
        condensed = _condense_bounty_breakdown(
            counts,
            max_chars=max(
                0, DASHBOARD_MAX_CHARS - utf16_len(header) - 1
            ),
        )
        text = header + "\n" + condensed if condensed else header
    tracker_url = normalize_url(
        resolve_tracker_public_url(tracker_public_url)
    )
    reply_markup = None
    if tracker_url:
        reply_markup = {
            "inline_keyboard": [
                [{"text": "Open tracker", "url": tracker_url}]
            ]
        }
    return {
        "key": CARD_BOUNTY_KEY,
        "kind": CARD_BOUNTY_KEY,
        "item_id": None,
        "token": None,
        "html": text,
        "content_hash": dashboard_card_hash(text, reply_markup),
        "reply_markup": reply_markup,
    }


def _render_item_card(
    item: dict[str, Any], *, tracker_public_url: str | None = None
) -> dict[str, Any]:
    item_id = str(item.get("id") or "").strip()
    token = item_callback_token(item_id)
    title_raw = redact_card_text(
        _truncate_raw(
            item.get("title") or item_id or "Item", CARD_ITEM_TITLE_LIMIT
        )
    )
    detail_raw = redact_card_text(
        _truncate_raw(item.get("detail"), CARD_ITEM_DETAIL_LIMIT)
    )
    severity = normalize_severity(item.get("severity"))
    label = _SEVERITY_LABELS.get(severity, "")
    title = html.escape(title_raw, quote=False)
    if label:
        header = (
            f"<b>{html.escape(label, quote=False)}: {title}</b>"
        )
    else:
        header = f"<b>{title}</b>"
    lines = [header]
    if detail_raw:
        lines.append(html.escape(detail_raw, quote=False))
    html_text = "\n".join(lines)
    if utf16_len(html_text) > CARD_ITEM_MAX_CHARS:
        detail_raw = _truncate_raw(detail_raw, 240)
        lines = [header]
        if detail_raw:
            lines.append(html.escape(detail_raw, quote=False))
        html_text = "\n".join(lines)
    buttons: list[dict[str, str]] = []
    url = resolve_item_target_url(
        item, tracker_public_url=tracker_public_url
    )
    if url:
        buttons.append(
            {
                "text": "Sign in" if _is_login_gate_card(item) else "Open",
                "url": url,
            }
        )
    callback_data = item_done_callback_data(item_id)
    if callback_data_bytes(callback_data) > MAX_CALLBACK_DATA_BYTES:
        raise ValueError("callback_data exceeds Telegram's 64-byte limit")
    buttons.append(
        {
            "text": item_action_label(item),
            "callback_data": callback_data,
        }
    )
    reply_markup = {"inline_keyboard": [buttons]}
    return {
        "key": f"{CARD_ITEM_PREFIX}{item_id}",
        "kind": "item",
        "item_id": item_id,
        "token": token,
        "html": html_text,
        "content_hash": dashboard_card_hash(html_text, reply_markup),
        "reply_markup": reply_markup,
    }


def render_dashboard_cards(
    items: list[dict[str, Any]],
    *,
    now: Any = None,
    tracker_public_url: str | None = None,
    credit_lines: list[str] | tuple[str, ...] | None = None,
    notice: Any = None,
) -> list[dict[str, Any]]:
    """Render the status, grouped-bounty, and per-item Telegram cards."""
    ordered = _ordered_items(items)
    bounty_items = [
        item for item in ordered if _is_bounty_approval_item(item)
    ]
    item_cards = [
        item for item in ordered if not _is_bounty_approval_item(item)
    ]
    cards = [
        _render_status_card(
            ordered,
            now=now,
            credit_lines=credit_lines,
            notice=notice,
        )
    ]
    if bounty_items:
        cards.append(
            _render_bounty_card(
                bounty_items, tracker_public_url=tracker_public_url
            )
        )
    resolved_tracker_url = resolve_tracker_public_url(tracker_public_url)
    cards.extend(
        _render_item_card(
            item, tracker_public_url=resolved_tracker_url
        )
        for item in item_cards
    )
    return cards


# -- source-backed tracker collector ---------------------------------------


_LOGIN_GATE_RE = re.compile(
    r"\b(?:login|log\s+in|sign\s+in|signin|session|expired|re-?auth)\b",
    re.IGNORECASE,
)
_VERIFY_GATE_RE = re.compile(
    r"\b(?:verify|verification)\b.*\b(?:id|identity)\b", re.IGNORECASE
)


def _url_host(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return (urllib.parse.urlparse(text).hostname or "").lower()
    except ValueError:
        return ""


def is_tracker_url(url: Any, tracker_public_url: Any = None) -> bool:
    """Return True when ``url`` points at the tracker web UI."""
    host = _url_host(url)
    if not host:
        return False
    tracker_hosts = {
        _url_host(DEFAULT_TRACKER_PUBLIC_URL),
        _url_host(resolve_tracker_public_url(tracker_public_url)),
    }
    tracker_hosts.discard("")
    return host in tracker_hosts


def _portal_fallback_url(portal_id: Any = "", portal_name: Any = "") -> str:
    keys: list[str] = []
    for value in (portal_id, portal_name):
        text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
        if not text:
            continue
        keys.extend(
            [text, text.replace(" ", "-"), text.replace(" ", "_")]
        )
    for key in keys:
        url = KNOWN_PORTAL_PUBLIC_URLS.get(key)
        if url:
            return url
    return ""


def resolve_portal_public_url(
    portal: dict[str, Any] | None,
    *,
    portal_id: Any = "",
    portal_name: Any = "",
    tracker_public_url: Any = None,
) -> str:
    """Resolve a portal target, preferring metadata over tracker fallbacks."""
    if isinstance(portal, dict):
        for key in ("url", "login_url", "homepage", "target_url", "portal_url"):
            candidate = normalize_url(portal.get(key))
            if candidate and not is_tracker_url(candidate, tracker_public_url):
                return candidate
    return _portal_fallback_url(portal_id, portal_name)


def resolve_item_target_url(
    item: dict[str, Any],
    *,
    tracker_public_url: Any = None,
) -> str:
    """Return the real action URL for an attention card.

    Login-gate cards must never fall back to the tracker UI: use the stored
    real target URL, a known public portal URL, or the generic GCP billing
    console for GCP sign-in items.
    """
    raw_url = normalize_url(item.get("url"))
    item_id = str(item.get("id") or "").strip()
    source = str(item.get("source") or "").strip()
    is_login_gate = (
        _is_login_gate_card(item)
        or item_id.startswith(
            ("portal-login-", "portal-verify-", "gcp-credits-login-")
        )
    )
    if not is_login_gate:
        return raw_url
    if raw_url and not is_tracker_url(raw_url, tracker_public_url):
        return raw_url
    if (
        item_id.startswith("gcp-credits-login-")
        or source == "gcp_credits:login"
        or source.startswith("gcp_credits:login")
    ):
        return GENERIC_GCP_BILLING_URL
    portal_id = ""
    for prefix in ("portal-login-", "portal-verify-"):
        if item_id.startswith(prefix):
            portal_id = item_id[len(prefix) :]
            break
    return _portal_fallback_url(
        portal_id, str(item.get("portal") or "").strip()
    )


def _tracker_bug_ready(bug: dict[str, Any], portal: dict[str, Any] | None) -> bool:
    """Match the tracker web UI's ``isReadyNow`` eligibility check."""
    if not isinstance(portal, dict):
        return False
    if not bug.get("verification_url"):
        return False
    if not bool(portal.get("open")):
        return False
    return not portal.get("reason")


def tracker_attention_items(
    board: dict[str, Any] | None,
    *,
    public_url: str = DEFAULT_TRACKER_PUBLIC_URL,
) -> list[dict[str, Any]]:
    """Translate a bug-tracker ``/api/board`` payload into attention items."""
    if not isinstance(board, dict):
        return []
    base = str(public_url or DEFAULT_TRACKER_PUBLIC_URL).rstrip("/")
    items: list[dict[str, Any]] = []

    portals = {
        str(portal.get("id")): portal
        for portal in (board.get("portals") or [])
        if isinstance(portal, dict) and portal.get("id")
    }

    for bug in board.get("bugs") or []:
        if not isinstance(bug, dict) or bug.get("stage") != "approve":
            continue
        bug_id = bug.get("id")
        if bug_id is None:
            continue
        portal = portals.get(str(bug.get("portal") or "")) or {}
        if not _tracker_bug_ready(bug, portal):
            continue
        portal_name = str(
            portal.get("name") or bug.get("portal") or ""
        ).strip()
        portal_url = resolve_portal_public_url(
            portal,
            portal_id=portal.get("id") or bug.get("portal") or "",
            portal_name=portal_name,
            tracker_public_url=public_url,
        )
        bug_url = (
            normalize_url(bug.get("portal_url"))
            or normalize_url(bug.get("review_url"))
            or normalize_url(bug.get("report_url"))
            or portal_url
            or f"{base}/#{bug_id}"
        )
        details: list[str] = []
        program = str(bug.get("program") or "").strip()
        if program:
            details.append(program)
        pay = bug.get("pay_usd")
        if isinstance(pay, (int, float)) and pay > 0:
            details.append(f"${pay:,.0f} estimated")
        chance = bug.get("chance")
        if isinstance(chance, (int, float)):
            details.append(f"{chance:g}% chance")
        if bug.get("weak"):
            details.append("weak score")
        title = _truncate_raw(bug.get("title") or f"Bounty #{bug_id}", 120)
        item = {
            "id": f"bounty-approval-{bug_id}",
            "category": "Approvals / Bounty",
            "title": f"Approval needed: Bounty #{bug_id}",
            "detail": " · ".join(details) or title,
            "url": bug_url,
            "severity": "urgent",
            "source": "bug_tracker",
            "notify": True,
        }
        if portal_name:
            item["portal"] = portal_name
        items.append(item)

    for portal_id, portal in portals.items():
        reason = str(portal.get("reason") or "").strip()
        if not reason:
            continue
        portal_name = str(portal.get("name") or portal_id).strip()
        url = resolve_portal_public_url(
            portal,
            portal_id=portal_id,
            portal_name=portal_name,
            tracker_public_url=public_url,
        )
        if _LOGIN_GATE_RE.search(reason):
            items.append(
                {
                    "id": f"portal-login-{portal_id}",
                    "category": "Logins / Human Gates",
                    "title": f"Sign in to {portal_name}",
                    "detail": reason,
                    "url": url,
                    "severity": "urgent",
                    "source": "bug_tracker",
                    "notify": True,
                }
            )
        elif _VERIFY_GATE_RE.search(reason):
            items.append(
                {
                    "id": f"portal-verify-{portal_id}",
                    "category": "Logins / Human Gates",
                    "title": f"Verify ID for {portal_name}",
                    "detail": reason,
                    "url": url,
                    "severity": "urgent",
                    "source": "bug_tracker",
                    "notify": True,
                }
            )
    return items


def fetch_tracker_board(
    url: str, *, timeout: float = DEFAULT_TRACKER_TIMEOUT
) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "telegram-assistant/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"tracker fetch failed: {error}") from error
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise RuntimeError("tracker returned invalid JSON") from error
    if not isinstance(data, dict):
        raise RuntimeError("tracker returned unexpected payload")
    return data


def sync_tracker_attention(
    board_url: str,
    *,
    public_url: str = DEFAULT_TRACKER_PUBLIC_URL,
    state_dir: Path | str | None = None,
    state_file: Path | str | None = None,
    now: Any = None,
    board: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TRACKER_TIMEOUT,
) -> dict[str, int]:
    payload = (
        board
        if board is not None
        else fetch_tracker_board(board_url, timeout=timeout)
    )
    items = tracker_attention_items(payload, public_url=public_url)
    return reconcile_source(
        "bug_tracker",
        items,
        state_dir=state_dir,
        state_file=state_file,
        now=now,
        seed_alerts=True,
    )


class AttentionStore:
    """Small thread-safe facade over the shared attention JSON file."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()

    def active_items(self, *, now: Any = None) -> list[dict[str, Any]]:
        with self._lock:
            return active_items(state_file=self.path, now=now)

    def upsert(
        self,
        item: dict[str, Any] | None = None,
        *,
        now: Any = None,
        ttl: float | int | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        with self._lock:
            return upsert_item(
                item,
                state_file=self.path,
                now=now,
                ttl=ttl,
                **fields,
            )

    def resolve(self, item_id: str, *, now: Any = None) -> bool:
        with self._lock:
            return resolve_item(item_id, state_file=self.path, now=now)

    def clear(self, *, now: Any = None, **kwargs: Any) -> int:
        with self._lock:
            return clear_items(state_file=self.path, now=now, **kwargs)

    def reconcile(
        self,
        source: str,
        items: list[dict[str, Any]],
        *,
        now: Any = None,
    ) -> dict[str, int]:
        with self._lock:
            return reconcile_source(
                source, items, state_file=self.path, now=now
            )

    def pending_alerts(
        self,
        items: list[dict[str, Any]] | None = None,
        *,
        now: Any = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            return pending_alert_items(
                items, state_file=self.path, now=now
            )

    def mark_alerted(
        self,
        item_id: str,
        fingerprint: str | None = None,
        *,
        now: Any = None,
    ) -> bool:
        with self._lock:
            return mark_alerted(
                item_id,
                fingerprint,
                state_file=self.path,
                now=now,
            )

    def snapshot(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "items": active_items(state_file=self.path),
        }


# -- CLI --------------------------------------------------------------------


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--json", action="store_true")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage the shared attention-item store."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    upsert = sub.add_parser("upsert", aliases=["add", "set"])
    upsert.add_argument("--id", required=True)
    upsert.add_argument("--category", default=None)
    upsert.add_argument("--title", default=None)
    upsert.add_argument("--detail", default=None)
    upsert.add_argument("--url", default=None)
    upsert.add_argument("--severity", "--priority", dest="severity", default=None)
    upsert.add_argument("--source", default=None)
    upsert.add_argument("--expires-at", default=None)
    upsert.add_argument("--ttl", type=float, default=None)
    upsert.add_argument("--notify", dest="notify", action="store_true", default=None)
    upsert.add_argument("--no-notify", dest="notify", action="store_false")
    upsert.add_argument("--now", default=None)
    _add_state_args(upsert)

    resolve = sub.add_parser("resolve")
    resolve.add_argument("--id", required=True)
    resolve.add_argument("--now", default=None)
    _add_state_args(resolve)

    clear = sub.add_parser("clear")
    clear.add_argument("--id", default=None)
    clear.add_argument("--source", default=None)
    clear.add_argument("--category", default=None)
    clear.add_argument("--prefix", default=None)
    clear.add_argument("--all", dest="clear_all", action="store_true")
    clear.add_argument("--now", default=None)
    _add_state_args(clear)

    list_parser = sub.add_parser("list")
    list_parser.add_argument("--now", default=None)
    _add_state_args(list_parser)

    render = sub.add_parser("render")
    render.add_argument("--now", default=None)
    render.add_argument("--plain", action="store_true")
    _add_state_args(render)

    notify = sub.add_parser("notify")
    notify.add_argument("text", nargs="*")
    notify.add_argument("--priority", "--severity", dest="priority", default=None)
    notify.add_argument("--category", default=None)
    notify.add_argument("--title", default=None)
    notify.add_argument("--detail", default=None)
    notify.add_argument("--url", default=None)
    notify.add_argument("--id", default=None)
    notify.add_argument("--source", default=None)
    notify.add_argument("--expires-at", default=None)
    notify.add_argument("--ttl", type=float, default=None)
    notify.add_argument("--notify", dest="notify", action="store_true", default=None)
    notify.add_argument("--no-notify", dest="notify", action="store_false")
    notify.add_argument("--resolve", action="store_true")
    notify.add_argument("--clear", action="store_true")
    notify.add_argument("--force", action="store_true")
    notify.add_argument("--dry-run", action="store_true")
    notify.add_argument("--now", default=None)
    _add_state_args(notify)
    return parser


def _notify_item_id(source: str, text: str) -> str:
    digest = hashlib.sha256(f"{source}:{text}".encode("utf-8")).hexdigest()[:12]
    return f"notify-{digest}"


def _cli_notify(args: argparse.Namespace) -> int:
    text = " ".join(args.text).strip()
    if not text and not sys.stdin.isatty():
        try:
            text = sys.stdin.read().strip()
        except OSError:
            text = ""
    if not text and not args.title:
        print("attention: notification text is required", file=sys.stderr)
        return 2
    priority = (
        args.priority
        or os.environ.get("ASSISTANT_NOTIFY_PRIORITY")
        or "normal"
    )
    severity = normalize_severity(priority)
    source = (
        args.source
        or os.environ.get("ASSISTANT_NOTIFY_SOURCE")
        or "assistant-notify"
    )
    item_id = (
        args.id
        or os.environ.get("ASSISTANT_NOTIFY_ID")
        or _notify_item_id(source, text or args.title or "")
    )
    if args.clear:
        count = clear_items(
            source=(
                args.source
                or os.environ.get("ASSISTANT_NOTIFY_SOURCE")
                or "assistant-notify"
            ),
            category=args.category
            or os.environ.get("ASSISTANT_NOTIFY_CATEGORY"),
            item_id=args.id or os.environ.get("ASSISTANT_NOTIFY_ID"),
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        if args.json:
            print(json.dumps({"cleared": count}, sort_keys=True))
        return 0
    if args.resolve:
        resolved = resolve_item(
            item_id,
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        if args.json:
            print(json.dumps({"resolved": resolved, "id": item_id}, sort_keys=True))
        return 0
    routine_probe = "\n".join(
        part
        for part in (
            text,
            args.title or os.environ.get("ASSISTANT_NOTIFY_TITLE") or "",
            args.detail or os.environ.get("ASSISTANT_NOTIFY_DETAIL") or "",
        )
        if part.strip()
    )
    if (
        not args.force
        and severity not in URGENT_SEVERITIES
        and (
            is_proactive_job_failure_text(routine_probe)
            or is_routine_status_text(routine_probe)
        )
    ):
        if args.json:
            reason = (
                "internal_proactive_failure"
                if is_proactive_job_failure_text(routine_probe)
                else "routine_status"
            )
            print(
                json.dumps(
                    {"suppressed": True, "reason": reason},
                    sort_keys=True,
                )
            )
        return 0
    title = args.title or os.environ.get("ASSISTANT_NOTIFY_TITLE")
    if not title:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        title = lines[0] if lines else item_id
        if args.detail is None and len(lines) > 1:
            detail = "\n".join(lines[1:])
        else:
            detail = ""
    else:
        detail = ""
    detail = (
        args.detail
        if args.detail is not None
        else (os.environ.get("ASSISTANT_NOTIFY_DETAIL") or detail)
    )
    category = (
        args.category
        or os.environ.get("ASSISTANT_NOTIFY_CATEGORY")
        or "Updates"
    )
    url = args.url or os.environ.get("ASSISTANT_NOTIFY_URL") or ""
    notify_flag = args.notify
    if notify_flag is None:
        env_push = os.environ.get("ASSISTANT_NOTIFY_PUSH")
        if env_push is None:
            env_push = os.environ.get("ASSISTANT_NOTIFY_ALERT")
        if env_push is not None:
            notify_flag = _parse_bool(env_push, severity in URGENT_SEVERITIES)
        else:
            notify_flag = severity in URGENT_SEVERITIES
    expires_at = args.expires_at or os.environ.get("ASSISTANT_NOTIFY_EXPIRES_AT")
    ttl = args.ttl
    if ttl is None and expires_at is None:
        env_ttl = (
            os.environ.get("ASSISTANT_NOTIFY_TTL")
            or os.environ.get("ASSISTANT_NOTIFY_TTL_SECONDS")
            or "86400"
        )
        try:
            ttl = float(env_ttl)
        except ValueError:
            ttl = 86400.0
    item = {
        "id": item_id,
        "category": category,
        "title": title[:MAX_TITLE_CHARS],
        "detail": detail,
        "url": url,
        "severity": severity,
        "source": source,
        "expires_at": expires_at,
        "notify": bool(notify_flag),
    }
    if args.dry_run:
        print(json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    saved = upsert_item(
        item,
        state_dir=args.state_dir,
        state_file=args.state_file,
        now=args.now,
        ttl=ttl if expires_at is None else None,
    )
    if args.json:
        print(json.dumps(saved, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    command = args.command
    if command == "notify":
        return _cli_notify(args)
    if command in {"upsert", "add", "set"}:
        data: dict[str, Any] = {"id": args.id}
        for field in (
            "category",
            "title",
            "detail",
            "url",
            "severity",
            "source",
            "expires_at",
        ):
            value = getattr(args, field, None)
            if value is not None:
                data[field] = value
        if args.notify is not None:
            data["notify"] = args.notify
        saved = upsert_item(
            data,
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
            ttl=args.ttl,
        )
        if args.json:
            print(json.dumps(saved, ensure_ascii=False, sort_keys=True))
        return 0
    if command == "resolve":
        removed = resolve_item(
            args.id,
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        if args.json:
            print(json.dumps({"resolved": removed, "id": args.id}, sort_keys=True))
        return 0
    if command == "clear":
        removed = clear_items(
            source=args.source,
            category=args.category,
            prefix=args.prefix,
            item_id=args.id,
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        if args.json:
            print(json.dumps({"cleared": removed}, sort_keys=True))
        return 0
    if command == "list":
        items = active_items(
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        if args.json:
            print(json.dumps(items, ensure_ascii=False, sort_keys=True))
        else:
            for item in items:
                print(
                    f"[{item['severity']}] {item['category']} — "
                    f"{item['title']} ({item['id']})"
                )
        return 0
    if command == "render":
        items = active_items(
            state_dir=args.state_dir,
            state_file=args.state_file,
            now=args.now,
        )
        credit_lines: list[str] = []
        try:
            import gcp_credits

            base_dir = (
                Path(args.state_dir)
                if args.state_dir
                else (
                    Path(args.state_file).parent
                    if args.state_file
                    else default_state_dir()
                )
            )
            credit_lines = gcp_credits.credit_burn_lines_for_state_dir(
                base_dir, now=args.now
            )
        except Exception:
            credit_lines = []
        rendered = (
            render_dashboard_text(
                items, now=args.now, credit_lines=credit_lines
            )
            if args.plain
            else render_dashboard_html(
                items, now=args.now, credit_lines=credit_lines
            )
        )
        print(rendered)
        return 0
    parser.error(f"unknown command: {command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
