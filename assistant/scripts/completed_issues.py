#!/usr/bin/env python3
"""Track recently completed GitHub issues for the assistant dashboard.

An issue counts as completed when GitHub reports state_reason "completed"
(the same status the T3 issue tracker shows as Completed). The proactive
worker refreshes state/completed-issues.json; web.py only reads that file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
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
    parse_datetime,
    secret,
    utc_now,
)

DEFAULT_LOGIN = "givilamer2"
DEFAULT_DAYS = 30
DEFAULT_LIMIT = 0  # 0 fetches every page instead of truncating the dashboard list
STATE_FILE = "completed-issues.json"
SEARCH_URL = "https://api.github.com/search/issues"


def configured_login() -> str:
    value = os.environ.get("GITHUB_ISSUES_LOGIN") or secret(
        "GITHUB_ISSUES_LOGIN", DEFAULT_LOGIN
    )
    return str(value or DEFAULT_LOGIN).strip() or DEFAULT_LOGIN


def configured_days() -> int:
    try:
        return max(1, int(os.environ.get("GITHUB_ISSUES_DAYS") or secret("GITHUB_ISSUES_DAYS", str(DEFAULT_DAYS))))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def configured_limit() -> int:
    try:
        return max(0, int(os.environ.get("GITHUB_ISSUES_LIMIT") or secret("GITHUB_ISSUES_LIMIT", str(DEFAULT_LIMIT))))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def github_token() -> str:
    return (secret("GITHUB_TOKEN") or secret("GH_TOKEN") or "").strip()


def build_query(login: str, since: datetime) -> str:
    stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"author:{login} is:issue is:closed reason:completed "
        f"closed:>={stamp}"
    )


def _search_issues(query: str, token: str, page: int = 1, timeout: float = 20) -> dict:
    params = urllib.parse.urlencode(
        {
            "q": query,
            "sort": "updated",
            "order": "desc",
            "per_page": 100,
            "page": max(1, int(page)),
        }
    )
    request = urllib.request.Request(
        f"{SEARCH_URL}?{params}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        try:
            detail = error.read(300).decode("utf-8", "replace").strip()
        except OSError:
            detail = ""
        raise RuntimeError(
            f"GitHub issue search returned HTTP {error.code}: {detail or error.reason}"
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"GitHub issue search failed: {error}") from error
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        raise RuntimeError("GitHub issue search returned invalid JSON") from error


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
    while True:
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


def run_once(
    *,
    now: datetime | None = None,
    fetch_fn=None,
    state_dir: Path | None = None,
    dry_run: bool = False,
) -> dict:
    directory = Path(state_dir or STATE_DIR)
    if fetch_fn is None:
        state = fetch_completed_issues(now=now)
    else:
        state = fetch_fn()
        if isinstance(state, dict):
            state = dict(state)
            state.setdefault("checked_at", (now or utc_now()).isoformat())
    if not dry_run:
        atomic_write_json(directory / STATE_FILE, state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--login")
    parser.add_argument("--days", type=int)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    state = fetch_completed_issues(
        login=args.login,
        days=args.days,
        limit=args.limit,
    )
    if not args.dry_run:
        atomic_write_json(STATE_DIR / STATE_FILE, state)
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
