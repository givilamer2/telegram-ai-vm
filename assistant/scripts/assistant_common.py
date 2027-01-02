"""Shared helpers for the Telegram assistant scripts.

Keep this module stdlib-only so the free VM needs only Python plus the small
calendar dependencies. Nothing here should ever log a secret.
"""

from __future__ import annotations

import json
import hashlib
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo(os.environ.get("ASSISTANT_TIMEZONE", "Europe/Oslo"))
STATE_DIR = Path(
    os.environ.get(
        "ASSISTANT_STATE_DIR",
        "/var/lib/telegram-assistant/agents/assistant/workspace/state",
    )
)
CONFIG_DIR = Path(os.environ.get("ASSISTANT_CONFIG_DIR", "/var/lib/telegram-assistant"))
SECRETS_FILE = Path(
    os.environ.get("ASSISTANT_SECRETS_FILE", "/etc/telegram-assistant/secrets.env")
)
NOTIFY_BIN = os.environ.get("ASSISTANT_NOTIFY_BIN", "/usr/local/bin/assistant-notify")
USER_AGENT = os.environ.get(
    "ASSISTANT_USER_AGENT",
    "telegram-assistant/1.0 (+https://github.com/givilamer2/telegram-ai-vm)",
)


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", file=sys.stderr, flush=True)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def local_now() -> datetime:
    return utc_now().astimezone(TIMEZONE)


def parse_datetime(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as error:
        log(f"cannot read {path}: {error}")
        return default


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values
    except OSError as error:
        log(f"cannot read secrets file {path}: {error}")
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def secret(name: str, default: str = "") -> str:
    return os.environ.get(name) or load_env_file(SECRETS_FILE).get(name, default)


def http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20,
    retries: int = 2,
) -> str:
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            body = error.read(512).decode("utf-8", "replace")
            last_error = RuntimeError(f"HTTP {error.code} from {url}: {body.strip()}")
            if error.code < 500 and error.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = error
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1) + random.random())
    raise RuntimeError(f"GET {url} failed: {last_error}")


def http_get_json(url: str, **kwargs):
    return json.loads(http_get(url, **kwargs))


def sqlite_connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=20000")
    return connection


def notify_mode() -> str:
    """Return ``attention`` (default) or legacy ``direct`` delivery mode."""
    mode = (os.environ.get("ASSISTANT_NOTIFY_MODE") or "").strip().lower()
    if mode:
        return "direct" if mode in {"direct", "legacy", "telegram"} else "attention"
    if os.environ.get("ASSISTANT_NOTIFY_DIRECT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return "direct"
    return "attention"


def _direct_notify(message: str) -> bool:
    for attempt in range(3):
        try:
            result = subprocess.run(
                [NOTIFY_BIN, message],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            log(f"notify attempt {attempt + 1} failed: {error}")
        else:
            if result.returncode == 0:
                return True
            log(
                "notify attempt "
                f"{attempt + 1} failed: {result.stderr.strip()[:200]}"
            )
        time.sleep(1.5 * (attempt + 1))
    return False


def notify(
    text: str,
    *,
    priority: str = "normal",
    dry_run: bool = False,
    category: str | None = None,
    title: str | None = None,
    detail: str | None = None,
    item_id: str | None = None,
    url: str | None = None,
    source: str | None = None,
    expires_at: str | None = None,
    push: bool | None = None,
    ttl: float | int | None = None,
    resolve: bool = False,
    clear: bool = False,
    state_dir: Path | str | None = None,
    mode: str | None = None,
) -> bool:
    """Record a notification for the attention dashboard (default).

    Routine/all-green chatter is suppressed, normal items appear only on the
    live dashboard, and urgent/critical items with ``push`` enabled are
    delivered once by ``t3_chat_bridge``.  Legacy immediate Telegram delivery
    remains available with ``ASSISTANT_NOTIFY_MODE=direct`` (or ``--direct``).
    """
    message = (text or "").strip()
    if not message:
        return False
    selected_mode = (mode or notify_mode()).strip().lower()
    if selected_mode in {"direct", "legacy", "telegram"}:
        if dry_run:
            print(f"[dry-run notify:{priority}] {message}")
            return True
        return _direct_notify(message)

    from attention import (  # lazy import avoids a module cycle
        URGENT_SEVERITIES,
        clear_items,
        is_routine_status_text,
        normalize_severity,
        resolve_item,
        upsert_item,
    )

    severity = normalize_severity(priority)
    if dry_run:
        print(f"[dry-run notify:{priority}] {message}")
        return True
    source_name = source or "notify"
    target_id = item_id or (
        "notify-"
        + hashlib.sha256(f"{source_name}:{message}".encode("utf-8")).hexdigest()[:12]
    )
    try:
        if clear:
            clear_items(source=source, state_dir=state_dir)
            return True
        if resolve:
            return resolve_item(target_id, state_dir=state_dir)
        routine_probe = "\n".join(
            part
            for part in (message, title or "", detail or "")
            if part.strip()
        )
        if severity not in URGENT_SEVERITIES and is_routine_status_text(
            routine_probe
        ):
            return True
        if title is None:
            lines = [line.strip() for line in message.splitlines() if line.strip()]
            title_value = lines[0] if lines else target_id
            detail_value = "\n".join(lines[1:]) if len(lines) > 1 else ""
        else:
            title_value = title
            detail_value = ""
        item = {
            "id": target_id,
            "category": category or "Updates",
            "title": title_value,
            "detail": detail if detail is not None else detail_value,
            "url": url or "",
            "severity": severity,
            "source": source_name,
            "notify": (
                bool(push)
                if push is not None
                else severity in URGENT_SEVERITIES
            ),
        }
        if expires_at is not None:
            item["expires_at"] = expires_at
        upsert_item(
            item,
            state_dir=state_dir,
            ttl=(
                ttl
                if expires_at is None and ttl is not None
                else (86400 if expires_at is None else None)
            ),
        )
        return True
    except Exception as error:  # keep callers resilient to state I/O errors
        log(f"notify attention store failed: {error}")
        return False


def split_csv(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,\n]", value) if part.strip()]
