#!/usr/bin/env python3
"""Track recently completed GitHub issues for the assistant dashboard.

An issue counts as completed when GitHub reports state_reason "completed"
(the same status the T3 issue tracker shows as Completed). The proactive
worker refreshes state/completed-issues.json; web.py only reads that file.
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import (  # noqa: E402
    STATE_DIR,
    USER_AGENT,
    atomic_write_json,
    load_json,
    parse_datetime,
    secret,
    utc_now,
)

DEFAULT_LOGIN = "givilamer2"
DEFAULT_DAYS = 30
DEFAULT_LIMIT = 0  # 0 fetches every page instead of truncating the dashboard list
STATE_FILE = "completed-issues.json"
SEARCH_STATE_FILE = "github-issues-search-state.json"
SEARCH_CACHE_FILE = "github-issues-search-cache.json"
SEARCH_URL = "https://api.github.com/search/issues"
DEFAULT_BACKOFF_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 3600.0
DEFAULT_SEARCH_SPACING_SECONDS = 1.5
DEFAULT_MIN_REFRESH_SECONDS = 1800.0
BACKOFF_JITTER_LOW = 0.85
BACKOFF_JITTER_HIGH = 1.15
MAX_CACHE_PAGES = 20


class GitHubIssueSearchError(RuntimeError):
    """Structured GitHub Search error carrying retry/backoff metadata."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        rate_limit_reset_seconds: float | None = None,
        backoff_seconds: float | None = None,
        cooldown_until: str | None = None,
        rate_limited: bool = False,
        retryable: bool = False,
        response_message: str = "",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.rate_limit_reset_seconds = rate_limit_reset_seconds
        self.backoff_seconds = backoff_seconds
        self.cooldown_until = cooldown_until
        self.rate_limited = rate_limited
        self.retryable = retryable
        self.response_message = response_message


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _safe_message_text(value, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _configured_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name) or secret(name, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def configured_login() -> str:
    value = os.environ.get("GITHUB_ISSUES_LOGIN") or secret(
        "GITHUB_ISSUES_LOGIN", DEFAULT_LOGIN
    )
    return str(value or DEFAULT_LOGIN).strip() or DEFAULT_LOGIN


def configured_days() -> int:
    try:
        return max(
            1,
            int(
                os.environ.get("GITHUB_ISSUES_DAYS")
                or secret("GITHUB_ISSUES_DAYS", str(DEFAULT_DAYS))
            ),
        )
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def configured_limit() -> int:
    try:
        return max(
            0,
            int(
                os.environ.get("GITHUB_ISSUES_LIMIT")
                or secret("GITHUB_ISSUES_LIMIT", str(DEFAULT_LIMIT))
            ),
        )
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def configured_search_spacing() -> float:
    return _configured_float(
        "GITHUB_ISSUES_SEARCH_SPACING_SECONDS",
        DEFAULT_SEARCH_SPACING_SECONDS,
        0.0,
    )


def configured_min_refresh_interval() -> float:
    return _configured_float(
        "GITHUB_ISSUES_MIN_REFRESH_SECONDS",
        DEFAULT_MIN_REFRESH_SECONDS,
        0.0,
    )


def github_token() -> str:
    return (secret("GITHUB_TOKEN") or secret("GH_TOKEN") or "").strip()


def build_query(login: str, since: datetime) -> str:
    stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"author:{login} is:issue is:closed reason:completed "
        f"closed:>={stamp}"
    )


def _header_value(headers, *names: str) -> str | None:
    if not headers:
        return None
    try:
        lowered = {
            str(key).lower(): str(value) for key, value in headers.items()
        }
    except (AttributeError, TypeError, ValueError):
        return None
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return None


def _response_message(body: str) -> str:
    text = (body or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        message = str(parsed.get("message") or "").strip()
        if message:
            return _safe_message_text(message)
    return _safe_message_text(text)


def _parse_retry_after(value, now_dt: datetime) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delta = parsed.astimezone(timezone.utc) - _utc(now_dt)
        return max(0.0, delta.total_seconds())
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _parse_rate_limit_reset(value, now_dt: datetime) -> float | None:
    if value is None:
        return None
    try:
        stamp = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(stamp):
        return None
    return max(0.0, stamp - _utc(now_dt).timestamp())


def _raise_search_http_error(
    error: urllib.error.HTTPError, now_dt: datetime
) -> None:
    status = int(getattr(error, "code", 0) or 0)
    headers = getattr(error, "headers", None)
    try:
        raw_body = error.read(4096).decode("utf-8", "replace")
    except Exception:
        raw_body = ""
    response_message = _response_message(raw_body)
    reason = _safe_message_text(getattr(error, "reason", "") or "")
    message_text = response_message or reason or "request failed"
    lowered = message_text.lower()
    rate_limited = status == 429 or (
        status == 403
        and any(
            token in lowered
            for token in (
                "secondary rate limit",
                "rate limit",
                "abuse",
                "too many",
            )
        )
    )
    retry_after_raw = _header_value(headers, "Retry-After")
    reset_raw = _header_value(headers, "X-RateLimit-Reset")
    retry_after = _parse_retry_after(retry_after_raw, now_dt)
    reset_delay = _parse_rate_limit_reset(reset_raw, now_dt)
    message = f"GitHub issue search returned HTTP {status}: {message_text}"
    raise GitHubIssueSearchError(
        _safe_message_text(message, limit=360),
        status_code=status,
        retry_after_seconds=retry_after,
        rate_limit_reset_seconds=reset_delay,
        rate_limited=rate_limited,
        retryable=rate_limited or status >= 500,
        response_message=response_message,
    ) from error


def _http_search(
    query: str,
    token: str,
    page: int = 1,
    timeout: float = 20,
    *,
    etag: str | None = None,
    now: datetime | None = None,
) -> tuple[dict | None, dict]:
    """Perform one conditional Search API request.

    Returns ``(payload, meta)``.  ``payload`` is None for ``304 Not Modified``
    responses; callers can then reuse their cached payload.
    """
    current = _utc(now or utc_now())
    params = urllib.parse.urlencode(
        {
            "q": query,
            "sort": "updated",
            "order": "desc",
            "per_page": 100,
            "page": max(1, int(page)),
        }
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(f"{SEARCH_URL}?{params}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status_code = int(
                getattr(response, "status", None)
                or response.getcode()
                or 200
            )
            body = response.read().decode("utf-8", "replace")
            new_etag = _header_value(
                getattr(response, "headers", None), "ETag"
            )
    except urllib.error.HTTPError as error:
        if int(getattr(error, "code", 0) or 0) == 304:
            new_etag = (
                _header_value(getattr(error, "headers", None), "ETag")
                or etag
            )
            return None, {
                "status_code": 304,
                "ok": True,
                "etag": new_etag,
                "not_modified": True,
            }
        _raise_search_http_error(error, current)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise GitHubIssueSearchError(
            _safe_message_text(
                f"GitHub issue search failed: {type(error).__name__}: {reason}"
            ),
            retryable=True,
        ) from error
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as error:
        raise GitHubIssueSearchError(
            "GitHub issue search returned invalid JSON",
            status_code=status_code,
            retryable=True,
        ) from error
    if not isinstance(payload, dict):
        raise GitHubIssueSearchError(
            "GitHub issue search returned an unexpected response",
            status_code=status_code,
            retryable=True,
        )
    return payload, {
        "status_code": status_code,
        "ok": True,
        "etag": new_etag,
        "not_modified": False,
    }


def _search_issues(
    query: str, token: str, page: int = 1, timeout: float = 20
) -> dict:
    payload, _ = _http_search(query, token, page=page, timeout=timeout)
    if payload is None:
        raise GitHubIssueSearchError(
            "GitHub issue search returned 304 without a cached response",
            status_code=304,
        )
    return payload


def _compute_backoff_seconds(
    *,
    status_code: int | None,
    retry_after_seconds: float | None,
    rate_limit_reset_seconds: float | None,
    consecutive_failures: int,
    base_seconds: float = DEFAULT_BACKOFF_SECONDS,
    max_seconds: float = MAX_BACKOFF_SECONDS,
) -> float:
    del status_code  # kept in the signature for readable call sites/tests
    header_delays = []
    for value in (retry_after_seconds, rate_limit_reset_seconds):
        if value is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric) and numeric >= 0:
            header_delays.append(numeric)
    exponent = min(max(0, int(consecutive_failures)), 6)
    exponential = min(
        max_seconds, max(0.0, base_seconds) * (2**exponent)
    )
    jitter = random.uniform(BACKOFF_JITTER_LOW, BACKOFF_JITTER_HIGH)
    delay = max(0.0, exponential * jitter)
    if header_delays:
        delay = max(delay, max(header_delays))
    else:
        delay = min(delay, max_seconds)
    return round(delay, 3)


def _search_cache_key(query: str, page: int) -> str:
    digest = hashlib.sha256(f"{query}|{int(page)}".encode("utf-8")).hexdigest()
    return digest[:32]


def load_search_cache(state_dir=None) -> dict[str, dict]:
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    data = load_json(base / SEARCH_CACHE_FILE, {})
    raw = data.get("pages") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    pages: dict[str, dict] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        etag = entry.get("etag")
        payload = entry.get("payload")
        if isinstance(etag, str) and etag and isinstance(payload, dict):
            pages[key] = {"etag": etag, "payload": payload}
    return pages


def save_search_cache(state_dir, pages: dict[str, dict]) -> None:
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    trimmed = dict(list(pages.items())[-MAX_CACHE_PAGES:])
    atomic_write_json(
        base / SEARCH_CACHE_FILE, {"version": 1, "pages": trimmed}
    )


def load_search_state(state_dir=None) -> dict:
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    raw = load_json(base / SEARCH_STATE_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    try:
        failures = max(0, int(raw.get("consecutive_failures") or 0))
    except (TypeError, ValueError):
        failures = 0
    state = {
        "version": 1,
        "consecutive_failures": failures,
        "cooldown_until": (
            raw.get("cooldown_until")
            if isinstance(raw.get("cooldown_until"), str)
            else None
        ),
        "last_attempt_at": (
            raw.get("last_attempt_at")
            if isinstance(raw.get("last_attempt_at"), str)
            else None
        ),
        "last_success_at": (
            raw.get("last_success_at")
            if isinstance(raw.get("last_success_at"), str)
            else None
        ),
        "last_error": (
            raw.get("last_error")
            if isinstance(raw.get("last_error"), str)
            else None
        ),
        "last_status_code": raw.get("last_status_code"),
        "last_retry_after_seconds": raw.get("last_retry_after_seconds"),
        "last_backoff_seconds": raw.get("last_backoff_seconds"),
        "last_rate_limit_reset_seconds": raw.get(
            "last_rate_limit_reset_seconds"
        ),
    }
    return state


def save_search_state(state_dir, state: dict) -> None:
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    atomic_write_json(base / SEARCH_STATE_FILE, state)


def _repository_from_url(repository_url) -> str:
    prefix = "https://api.github.com/repos/"
    text = str(repository_url or "").strip()
    if not text.startswith(prefix):
        return ""
    return text[len(prefix):].strip("/")


def _clean_issue(item, since: datetime) -> dict | None:
    if not isinstance(item, dict) or item.get("pull_request"):
        return None
    closed = parse_datetime(item.get("closed_at"))
    if closed is None or closed < since:
        return None
    reason = str(item.get("state_reason") or "").strip().lower()
    if reason and reason != "completed":
        return None
    url = str(item.get("html_url") or "").strip()
    if not url.startswith("https://github.com/"):
        return None
    title = " ".join(str(item.get("title") or "").split())
    if not title:
        return None
    try:
        number = int(item.get("number"))
    except (TypeError, ValueError):
        return None
    author = item.get("user") if isinstance(item.get("user"), dict) else {}
    labels = item.get("labels") if isinstance(item.get("labels"), list) else []
    return {
        "number": number,
        "title": title,
        "url": url,
        "repository": _repository_from_url(item.get("repository_url")),
        "closed_at": closed.astimezone(timezone.utc).isoformat(),
        "created_at": item.get("created_at"),
        "author": str(author.get("login") or ""),
        "labels": [
            str(label.get("name") if isinstance(label, dict) else label)
            for label in labels
            if str(label.get("name") if isinstance(label, dict) else label).strip()
        ][:10],
    }


def fetch_completed_issues(
    *,
    login: str | None = None,
    days: int | None = None,
    limit: int | None = None,
    now: datetime | None = None,
    token: str | None = None,
    search_fn=None,
    spacing_seconds: float = 0.0,
    sleep_fn=None,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    user = str(login or configured_login()).strip() or DEFAULT_LOGIN
    window_days = configured_days() if days is None else max(1, int(days))
    max_items = configured_limit() if limit is None else max(0, int(limit))
    since = current - timedelta(days=window_days)
    query = build_query(user, since)
    if search_fn is None:
        resolved_token = (token if token is not None else github_token()).strip()
        if not resolved_token:
            raise RuntimeError(
                "GitHub token is not configured (set GITHUB_TOKEN in secrets.env)"
            )
        search_fn = lambda q, page=1: _search_issues(q, resolved_token, page=page)  # noqa: E731
    per_page = 100
    raw_items: list = []
    total_count = 0
    page = 1
    first_page = True
    while True:
        if not first_page and spacing_seconds > 0:
            (sleep_fn or time.sleep)(spacing_seconds)
        first_page = False
        payload = search_fn(query, page)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise RuntimeError("GitHub issue search returned an unexpected response")
        if page == 1:
            try:
                total_count = int(payload.get("total_count") or 0)
            except (TypeError, ValueError):
                total_count = 0
        items = payload["items"]
        raw_items.extend(items)
        if not items or len(items) < per_page:
            break
        if max_items and len(raw_items) >= max_items:
            break
        if total_count and len(raw_items) >= total_count:
            break
        if page * per_page >= 1000:
            break
        page += 1
    issues = []
    for item in raw_items:
        cleaned = _clean_issue(item, since)
        if cleaned is not None:
            issues.append(cleaned)
    issues.sort(key=lambda item: item["closed_at"], reverse=True)
    if max_items:
        issues = issues[:max_items]
    return {
        "checked_at": current.astimezone(timezone.utc).isoformat(),
        "login": user,
        "window_days": window_days,
        "limit": max_items,
        "query": query,
        "total_count": total_count,
        "issues": issues,
    }


def _cached_state_valid(
    cached,
    *,
    login: str,
    days: int,
    limit: int,
) -> bool:
    if not isinstance(cached, dict):
        return False
    if not isinstance(cached.get("checked_at"), str):
        return False
    if not isinstance(cached.get("issues"), list):
        return False
    if str(cached.get("login") or "") != login:
        return False
    if int(cached.get("window_days") or 0) != int(days):
        return False
    if int(cached.get("limit") or 0) != int(limit):
        return False
    return True


def run_once(
    *,
    now: datetime | None = None,
    fetch_fn=None,
    state_dir: Path | None = None,
    dry_run: bool = False,
    login: str | None = None,
    days: int | None = None,
    limit: int | None = None,
    force: bool = False,
    sleep_fn=None,
) -> dict:
    directory = Path(state_dir or STATE_DIR)
    current = _utc(now or utc_now())
    if fetch_fn is not None:
        state = fetch_fn()
        if isinstance(state, dict):
            state = dict(state)
            state.setdefault("checked_at", current.isoformat())
        if not dry_run:
            atomic_write_json(directory / STATE_FILE, state)
        return state

    resolved_login = str(login or configured_login()).strip() or DEFAULT_LOGIN
    resolved_days = configured_days() if days is None else max(1, int(days))
    resolved_limit = configured_limit() if limit is None else max(0, int(limit))
    search_state = load_search_state(directory)
    cooldown_until = parse_datetime(search_state.get("cooldown_until"))
    if cooldown_until is not None and cooldown_until > current:
        remaining = max(0.0, (cooldown_until - current).total_seconds())
        status = search_state.get("last_status_code")
        status_int = (
            int(status)
            if isinstance(status, (int, float))
            and not isinstance(status, bool)
            else None
        )
        message = (
            f"GitHub issue search cooling down for "
            f"{int(math.ceil(remaining))}s"
            + (f" after HTTP {status_int}" if status_int is not None else "")
        )
        raise GitHubIssueSearchError(
            message,
            status_code=status_int,
            retry_after_seconds=search_state.get("last_retry_after_seconds"),
            backoff_seconds=remaining,
            cooldown_until=_utc(cooldown_until).isoformat(),
            rate_limited=True,
            retryable=True,
        )

    cached = load_json(directory / STATE_FILE, {})
    min_refresh = configured_min_refresh_interval()
    if (
        not force
        and min_refresh > 0
        and _cached_state_valid(
            cached,
            login=resolved_login,
            days=resolved_days,
            limit=resolved_limit,
        )
    ):
        cached_at = parse_datetime(cached.get("checked_at"))
        if cached_at is not None:
            elapsed = (current - cached_at).total_seconds()
            if 0 <= elapsed < min_refresh:
                return cached

    token = github_token()
    if not token:
        raise RuntimeError(
            "GitHub token is not configured (set GITHUB_TOKEN in secrets.env)"
        )
    cache_pages = load_search_cache(directory)

    def cached_search(query: str, page: int = 1) -> dict:
        key = _search_cache_key(query, page)
        entry = cache_pages.get(key) or {}
        etag = entry.get("etag") if isinstance(entry, dict) else None
        payload, meta = _http_search(
            query, token, page=page, etag=etag, now=current
        )
        if meta.get("not_modified"):
            cached_payload = (
                entry.get("payload") if isinstance(entry, dict) else None
            )
            if isinstance(cached_payload, dict):
                payload = cached_payload
            else:
                payload, meta = _http_search(
                    query, token, page=page, etag=None, now=current
                )
        if not isinstance(payload, dict) or not isinstance(
            payload.get("items"), list
        ):
            raise GitHubIssueSearchError(
                "GitHub issue search returned an unexpected response",
                status_code=(
                    int(meta.get("status_code") or 0) or None
                ),
                retryable=True,
            )
        new_etag = meta.get("etag")
        if isinstance(new_etag, str) and new_etag and not dry_run:
            cache_pages[key] = {"etag": new_etag, "payload": payload}
        return payload

    try:
        state = fetch_completed_issues(
            login=resolved_login,
            days=resolved_days,
            limit=resolved_limit,
            now=current,
            token=token,
            search_fn=cached_search,
            spacing_seconds=configured_search_spacing(),
            sleep_fn=sleep_fn,
        )
    except GitHubIssueSearchError as error:
        if not dry_run:
            search_state["last_attempt_at"] = current.isoformat()
            search_state["last_error"] = _safe_message_text(str(error))
            if error.status_code is not None:
                search_state["last_status_code"] = error.status_code
            if error.retry_after_seconds is not None:
                search_state["last_retry_after_seconds"] = (
                    error.retry_after_seconds
                )
            if error.rate_limit_reset_seconds is not None:
                search_state["last_rate_limit_reset_seconds"] = (
                    error.rate_limit_reset_seconds
                )
            if error.retryable:
                previous_failures = int(
                    search_state.get("consecutive_failures") or 0
                )
                delay = _compute_backoff_seconds(
                    status_code=error.status_code,
                    retry_after_seconds=error.retry_after_seconds,
                    rate_limit_reset_seconds=error.rate_limit_reset_seconds,
                    consecutive_failures=previous_failures,
                )
                cooldown = current + timedelta(seconds=delay)
                error.backoff_seconds = delay
                error.cooldown_until = cooldown.isoformat()
                search_state["consecutive_failures"] = previous_failures + 1
                search_state["cooldown_until"] = cooldown.isoformat()
                search_state["last_backoff_seconds"] = delay
            save_search_state(directory, search_state)
            save_search_cache(directory, cache_pages)
        raise

    if not dry_run:
        atomic_write_json(directory / STATE_FILE, state)
        save_search_cache(directory, cache_pages)
        search_state.update(
            {
                "consecutive_failures": 0,
                "cooldown_until": None,
                "last_attempt_at": current.isoformat(),
                "last_success_at": current.isoformat(),
                "last_error": None,
                "last_status_code": 200,
                "last_retry_after_seconds": None,
                "last_backoff_seconds": None,
                "last_rate_limit_reset_seconds": None,
            }
        )
        save_search_state(directory, search_state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--login")
    parser.add_argument("--days", type=int)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    try:
        state = run_once(
            login=args.login,
            days=args.days,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    except GitHubIssueSearchError as error:
        print(
            json.dumps(
                {
                    "error": str(error),
                    "status_code": error.status_code,
                    "retry_after_seconds": error.retry_after_seconds,
                    "backoff_seconds": error.backoff_seconds,
                    "cooldown_until": error.cooldown_until,
                },
                sort_keys=True,
            )
        )
        return 1
    print(
        json.dumps(
            {
                "checked_at": state["checked_at"],
                "login": state["login"],
                "window_days": state["window_days"],
                "total_count": state["total_count"],
                "count": len(state["issues"]),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
