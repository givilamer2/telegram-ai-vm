#!/usr/bin/env python3
"""Run declarative RSS/JSON/HTTP/ICS watches with per-item dedupe and cooldown."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    http_get,
    load_json,
    log,
    sqlite_connect,
    utc_now,
)

TAG_RE = re.compile(r"<[^>]+>")
WATCH_ATTENTION_SOURCE = "watch"
DEFAULT_WATCH_ITEM_TTL_SECONDS = 72 * 3600


def strip_html(value: str) -> str:
    return html.unescape(TAG_RE.sub(" ", value or "")).replace("\xa0", " ").strip()


def load_specs(path: Path | None = None) -> list[dict]:
    data = load_json(path or (STATE_DIR / "watches.json"), [])
    if isinstance(data, dict):
        data = data.get("watches", [])
    return [spec for spec in data if isinstance(spec, dict)] if isinstance(data, list) else []


def item_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:20]


def rss_items(text: str) -> list[dict]:
    root = ET.fromstring(text)
    items: list[dict] = []
    for node in root.findall(".//item"):
        title = strip_html(node.findtext("title", default=""))
        link = (node.findtext("link", default="") or "").strip()
        guid = (node.findtext("guid", default="") or "").strip()
        summary = strip_html(
            node.findtext("description", default="")
            or node.findtext("{http://purl.org/rss/1.0/modules/content/}encoded", default="")
        )
        key = guid or link or title
        items.append(
            {
                "id": key or item_id(title + summary),
                "title": title or summary[:80] or "New item",
                "link": link,
                "text": f"{title} {summary}".strip(),
                "value": None,
            }
        )
    if items:
        return items
    atom = {"a": "http://www.w3.org/2005/Atom"}
    for node in root.findall(".//a:entry", atom):
        title = strip_html(node.findtext("a:title", default="", namespaces=atom))
        link_node = node.find("a:link", atom)
        link = link_node.get("href", "") if link_node is not None else ""
        summary = strip_html(
            node.findtext("a:summary", default="", namespaces=atom)
            or node.findtext("a:content", default="", namespaces=atom)
        )
        key = node.findtext("a:id", default="", namespaces=atom) or link or title
        items.append(
            {
                "id": key or item_id(title + summary),
                "title": title or summary[:80] or "New item",
                "link": link,
                "text": f"{title} {summary}".strip(),
                "value": None,
            }
        )
    return items


def json_path(data, path: str):
    value = data
    for token in [part for part in path.split(".") if part]:
        if token.endswith("[]"):
            token = token[:-2]
            value = value.get(token) if isinstance(value, dict) else value
            if isinstance(value, list):
                return value
            return []
        if isinstance(value, dict):
            value = value.get(token)
        elif isinstance(value, list):
            try:
                value = value[int(token)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return value


def json_items(text: str, extract: dict) -> list[dict]:
    data = json.loads(text)
    values = json_path(data, str(extract.get("path") or ""))
    if not isinstance(values, list):
        values = [values]
    field = str(extract.get("field") or "")
    items = []
    for index, value in enumerate(values):
        if isinstance(value, dict):
            candidate = value.get(field) if field else value
            key = value.get("id") or value.get("uid") or value.get("key") or item_id(
                json.dumps(value, sort_keys=True)[:500]
            )
            title = value.get("title") or value.get("name") or str(candidate)
            link = value.get("link") or value.get("url") or ""
        else:
            candidate = value
            key = item_id(str(value))
            title = str(value)
            link = ""
        if candidate is None:
            continue
        items.append(
            {
                "id": str(key) or item_id(str(candidate)),
                "title": strip_html(str(title))[:160],
                "link": str(link),
                "text": json.dumps(value, ensure_ascii=False)[:1000],
                "value": candidate,
            }
        )
    return items


def regex_items(text: str, extract: dict) -> list[dict]:
    pattern = str(extract.get("path") or "")
    if not pattern:
        return [
            {
                "id": item_id(text),
                "title": text[:120],
                "link": "",
                "text": text,
                "value": text,
            }
        ]
    matches = re.findall(pattern, text)
    items = []
    for match in matches:
        value = match[0] if isinstance(match, tuple) and match else match
        value = str(value)
        items.append(
            {
                "id": item_id(value),
                "title": value[:120],
                "link": "",
                "text": value,
                "value": value,
            }
        )
    return items


def ics_items(text: str) -> list[dict]:
    items = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        summary = re.search(r"^SUMMARY:(.*)$", block, re.M)
        uid = re.search(r"^UID:(.*)$", block, re.M)
        start = re.search(r"^DTSTART[^:]*:(.*)$", block, re.M)
        title = strip_html(summary.group(1)) if summary else "New event"
        key = (uid.group(1) if uid else "") + "|" + (start.group(1) if start else "")
        items.append(
            {
                "id": key or item_id(title),
                "title": title,
                "link": "",
                "text": f"{title} {start.group(1) if start else ''}".strip(),
                "value": None,
            }
        )
    return items


def parse_items(spec: dict, text: str) -> list[dict]:
    source = spec.get("source") or {}
    kind = str(source.get("type") or "").lower()
    extract = spec.get("extract") or {}
    extract_type = str(extract.get("type") or "").lower()
    if kind == "rss" or extract_type == "rss":
        return rss_items(text)
    if kind == "json" or extract_type in {"json", "jsonpath"}:
        return json_items(text, extract)
    if kind == "ics" or extract_type == "ics":
        return ics_items(text)
    if kind == "http" or extract_type in {"regex", "text"}:
        return regex_items(text, extract)
    raise ValueError(f"unsupported watch source: {kind or extract_type or 'unknown'}")


def condition_matches(condition: dict, item: dict) -> bool:
    operator = str(condition.get("operator") or "changed").lower()
    if operator == "changed":
        return True
    expected = condition.get("value")
    candidate = item.get("value")
    if candidate is None:
        candidate = item.get("text", "")
    if operator in {"contains", "not_contains"}:
        found = str(expected).lower() in str(candidate).lower()
        return found if operator == "contains" else not found
    if operator in {"lt", "lte", "gt", "gte"}:
        try:
            left, right = float(candidate), float(expected)
        except (TypeError, ValueError):
            return False
        return {
            "lt": left < right,
            "lte": left <= right,
            "gt": left > right,
            "gte": left >= right,
        }[operator]
    if operator == "equals":
        return str(candidate) == str(expected)
    raise ValueError(f"unsupported condition: {operator}")


def open_db(path: Path) -> sqlite3.Connection:
    connection = sqlite_connect(path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS watch_seen (
            spec_id TEXT NOT NULL,
            item_key TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            alerted_at TEXT,
            PRIMARY KEY (spec_id, item_key)
        )
        """
    )
    connection.commit()
    return connection


def cooldown_active(
    connection: sqlite3.Connection, spec_id: str, now: datetime, cooldown_minutes: int
) -> bool:
    row = connection.execute(
        "SELECT MAX(alerted_at) FROM watch_seen WHERE spec_id = ? AND alerted_at IS NOT NULL",
        (spec_id,),
    ).fetchone()
    if not row or not row[0]:
        return False
    try:
        last = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now - last < timedelta(minutes=max(1, cooldown_minutes))


def render_message(template: str, item: dict, spec: dict) -> str:
    text = template or "{title}\n{link}"
    replacements = {
        "title": item.get("title", ""),
        "link": item.get("link", ""),
        "text": item.get("text", ""),
        "value": item.get("value", ""),
        "price": item.get("value", ""),
        "spec": spec.get("id", ""),
    }
    for key, value in replacements.items():
        text = text.replace("{" + key + "}", str(value if value is not None else ""))
    return text.strip()


def run_once(
    *,
    specs: list[dict] | None = None,
    now: datetime | None = None,
    fetch_fn=http_get,
    notify_fn=None,
    dry_run: bool = False,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    connection = open_db(STATE_DIR / "watch.db")
    stats = {"specs": 0, "items": 0, "sent": 0, "errors": 0, "skipped_t3": 0}
    try:
        item_ttl = float(
            os.environ.get(
                "WATCH_ITEM_TTL_SECONDS",
                str(DEFAULT_WATCH_ITEM_TTL_SECONDS),
            )
        )
    except ValueError:
        item_ttl = float(DEFAULT_WATCH_ITEM_TTL_SECONDS)
    for spec in specs if specs is not None else load_specs():
        spec_id = str(spec.get("id") or "").strip()
        if not spec_id or spec.get("enabled") is False:
            continue
        if str(spec.get("runner") or "local").lower() == "t3":
            stats["skipped_t3"] += 1
            continue
        stats["specs"] += 1
        try:
            source = spec.get("source") or {}
            url = str(source.get("url") or "")
            if not url:
                raise ValueError("missing source.url")
            text = fetch_fn(url, headers=source.get("headers"))
            items = parse_items(spec, text)
        except Exception as error:
            log(f"watch {spec_id} failed: {error}")
            stats["errors"] += 1
            continue
        cooldown = cooldown_active(
            connection, spec_id, current, int(spec.get("cooldown_minutes") or 360)
        )
        for item in items:
            stats["items"] += 1
            key = f"{item.get('id')}|{item.get('value')}"
            row = connection.execute(
                "SELECT alerted_at FROM watch_seen WHERE spec_id = ? AND item_key = ?",
                (spec_id, key),
            ).fetchone()
            condition = spec.get("condition") or {"operator": "changed"}
            matches = condition_matches(condition, item)
            operator = str(condition.get("operator") or "changed").lower()
            if operator == "changed":
                matches = row is None
            if not matches or (row and row["alerted_at"]):
                if row is None:
                    connection.execute(
                        "INSERT OR IGNORE INTO watch_seen (spec_id, item_key, first_seen) VALUES (?, ?, ?)",
                        (spec_id, key, current.isoformat()),
                    )
                continue
            if cooldown:
                continue
            message = render_message(str(spec.get("message") or "{title}\n{link}"), item, spec)
            item_link = str(item.get("link") or "").strip()
            attention_item = {
                "id": f"watch-{spec_id}-{item_id(key)}",
                "category": "Updates",
                "title": str(
                    item.get("title")
                    or spec.get("name")
                    or spec_id
                ).strip()
                or spec_id,
                "detail": message,
                "url": (
                    item_link
                    if item_link.startswith(("http://", "https://"))
                    else ""
                ),
                "severity": "normal",
                "source": WATCH_ATTENTION_SOURCE,
                "notify": False,
            }
            if dry_run:
                print(f"[dry-run watch:{spec_id}] {message}")
                ok = True
            else:
                store_ok = True
                try:
                    attention.upsert_item(
                        attention_item,
                        state_dir=STATE_DIR,
                        now=current,
                        ttl=item_ttl,
                    )
                except Exception as error:
                    log(f"watch attention upsert failed for {spec_id}: {error}")
                    store_ok = False
                if notify_fn is not None:
                    callback_ok = bool(
                        notify_fn(message, priority="normal")
                    )
                    ok = store_ok and callback_ok
                else:
                    ok = store_ok
            if ok:
                stats["sent"] += 1
                connection.execute(
                    """
                    INSERT INTO watch_seen (spec_id, item_key, first_seen, alerted_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(spec_id, item_key) DO UPDATE SET alerted_at=excluded.alerted_at
                    """,
                    (spec_id, key, current.isoformat(), current.isoformat()),
                )
                cooldown = True
            else:
                stats["errors"] += 1
    connection.commit()
    connection.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--id", dest="spec_id")
    args = parser.parse_args(argv)
    specs = load_specs()
    if args.spec_id:
        specs = [spec for spec in specs if str(spec.get("id")) == args.spec_id]
    result = run_once(specs=specs, dry_run=args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
