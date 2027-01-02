#!/usr/bin/env python3
"""Deterministic bidirectional Telegram <-> T3 Code bridge sidecar.

The owner talks to the Chief of Staff thread through Telegram private DMs:

* Inbound: long-poll Telegram ``getUpdates``, accept only owner private DMs
  (strict chat/user allowlist), deduplicate by ``update_id``, and send text
  messages to T3 with ``t3_thread_send`` (``mode="auto"`` and a
  ``tg-<update_id>`` client request id).
* Outbound: poll the configured T3 thread with ``t3_thread_read`` and forward
  completed local ``assistant_message`` items to Telegram only when
  ``active_channel == "telegram"``.  Tool calls, reasoning, user messages, and
  subagent chatter are never mirrored.  ``active_channel`` defaults to ``"t3"``
  (silent) until the owner sends a message or media from Telegram, and flips
  back to ``"t3"`` when a human owner ``user_message`` is observed from T3 UI.

State is persisted atomically in a single JSON file on the assistant state
volume.  On first start (or when the configured T3 thread changes) the
outbound cursor is seeded to the thread's current latest item so historical
Chief of Staff messages are never replayed into Telegram.

The process is stdlib-only.  Never log tokens, credentials, or message bodies.
"""

from __future__ import annotations

import copy
import html
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
import gcp_credits  # noqa: E402
from assistant_common import atomic_write_json, load_env_file  # noqa: E402


DEFAULT_STATE_FILE = (
    "/var/lib/telegram-assistant/agents/assistant/workspace/state/"
    "t3-chat-bridge.json"
)
DEFAULT_HEALTH_FILE = "/tmp/t3-chat-bridge-health.json"
DEFAULT_SECRETS_FILE = "/etc/telegram-assistant/secrets.env"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
OWNER_CARD_OUTBOX_FILE = "owner-card-outbox.json"

TELEGRAM_MAX_UTF16 = 4096
TELEGRAM_HTML_MAX_CHARS = 4000
TELEGRAM_LONG_POLL_TIMEOUT = 10
TELEGRAM_HTTP_TIMEOUT = 20
MCP_TIMEOUT = 25
POLL_INTERVAL = 2.0
STATUS_LOG_INTERVAL = 60.0
MAX_PAGE_ITEMS = 100
MAX_CHARS_PER_ITEM = 20000
MAX_SEEN_ITEM_IDS = 1000
MAX_BRIDGE_IDS = 500
MAX_TRACKED_SENT_MESSAGES = 200
MAX_CARD_MESSAGES = 200
MAX_EXCHANGE_MESSAGES = 500
MAX_SETTLED_MESSAGES = 20
MAX_CALLBACK_TOKENS = 500
MAX_DISMISSALS = 500
CLEAR_DELETE_WINDOW_SECONDS = 48 * 3600
CHAT_SETTLE_CALLBACK = "chat:settle"
CHAT_DISMISS_PREFIX = "chat:d:"
DEFAULT_DASHBOARD_POLL_INTERVAL = 5.0
DEFAULT_TRACKER_TIMEOUT = 15.0
STATUS_TRACKER_SYNC_TIMEOUT = 5.0
DEFAULT_ACTIVE_CHANNEL = "t3"
ACTIVE_CHANNELS = frozenset({"t3", "telegram"})
NON_HUMAN_CREATION_SOURCES = frozenset({"mcp", "server", "provider"})
NON_HUMAN_USER_MESSAGE_PREFIXES = (
    "[T3 Code:",
    "Delegated task finished.",
    "Delegated tasks finished.",
)
_DELEGATED_TASK_QUESTION_RE = re.compile(
    r"^Delegated task \S+ (?:asked a question|is blocked on a question)\b"
)
MAX_ATTEMPTS = 3
BACKOFF_BASE = 1.0
MAX_BACKOFF = 10.0

MEDIA_NOTICE = (
    "I support text messages, photos, documents/files, voice notes, and audio "
    "right now. Other media types (videos, stickers, locations, contacts, "
    "polls, etc.) aren't supported yet."
)
TELEGRAM_MAX_FILE_BYTES = 20 * 1024 * 1024
T3_MAX_IMAGE_BYTES = 10 * 1024 * 1024
T3_MAX_FILE_BYTES = 50 * 1024 * 1024
T3_MAX_MESSAGE_CHARS = 120000
DOWNLOAD_CHUNK_BYTES = 64 * 1024
UPLOAD_TIMEOUT = 60
ALLOWED_IMAGE_MIME_TYPES = frozenset(
    {"image/gif", "image/jpeg", "image/png", "image/webp"}
)
_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/svg+xml": ".svg",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
}
_EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".svg": "image/svg+xml",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".weba": "audio/webm",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
CLEAR_COMMAND_RE = re.compile(
    r"^\s*/clear(?:@[A-Za-z0-9_]+)?\s*$", re.IGNORECASE
)
START_COMMAND_RE = re.compile(
    r"^\s*/start(?:@[A-Za-z0-9_]+)?(?:\s+[\s\S]*)?\s*$",
    re.IGNORECASE,
)
SETTLE_COMMAND_RE = re.compile(
    r"^\s*/settle(?:@[A-Za-z0-9_]+)?\s*$", re.IGNORECASE
)
STATUS_COMMAND_RE = re.compile(
    r"^\s*/status(?:@[A-Za-z0-9_]+)?\s*$", re.IGNORECASE
)
BOT_COMMANDS: tuple[dict[str, str], ...] = (
    {
        "command": "status",
        "description": "Show items needing your attention",
    },
    {
        "command": "settle",
        "description": "Clear settled chat into one summary",
    },
    {
        "command": "clear",
        "description": "Delete tracked messages and reset chat",
    },
    {
        "command": "start",
        "description": "Show bot help / quick status",
    },
)
START_HELP_HTML = (
    "<b>Telegram assistant</b>\n"
    "/status — show items needing your attention\n"
    "/settle — clear settled chat into one summary\n"
    "/clear — delete tracked messages and reset chat\n"
    "/start — show bot help / quick status"
)
MEDIA_KEYS = (
    "photo",
    "voice",
    "audio",
    "document",
    "video",
    "video_note",
    "sticker",
    "animation",
    "contact",
    "location",
    "venue",
    "poll",
    "dice",
    "game",
    "invoice",
    "successful_payment",
    "story",
    "paid_media",
    "giveaway",
    "users_shared",
    "chat_shared",
)
NON_TERMINAL_STATUSES = {
    "idle",
    "preparing",
    "queued",
    "starting",
    "running",
    "waiting",
    "pending",
}

_REDACT_VALUES: tuple[str, ...] = ()


def configure_redaction(*values: str) -> None:
    """Register secret values that must never appear in structured logs."""
    global _REDACT_VALUES
    _REDACT_VALUES = tuple(
        sorted({str(value) for value in values if value}, key=len, reverse=True)
    )


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        for secret in _REDACT_VALUES:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    return value


def log_event(event: str, **fields: Any) -> None:
    """Emit one safe structured JSON log line on stdout."""
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z",
        "event": event,
    }
    record.update(_redact(fields))
    print(json.dumps(record, ensure_ascii=False, sort_keys=True), flush=True)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def is_clear_command(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    return bool(CLEAR_COMMAND_RE.fullmatch(text.strip()))


def is_start_command(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    return bool(START_COMMAND_RE.fullmatch(text))


def is_settle_command(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    return bool(SETTLE_COMMAND_RE.fullmatch(text))


def is_status_command(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    return bool(STATUS_COMMAND_RE.fullmatch(text))


@dataclass(frozen=True)
class BridgeConfig:
    telegram_token: str
    owner_id: str
    mcp_url: str
    mcp_token: str
    thread_id: str
    state_file: Path = Path(DEFAULT_STATE_FILE)
    health_file: Path = Path(DEFAULT_HEALTH_FILE)
    telegram_api_base: str = DEFAULT_TELEGRAM_API_BASE
    poll_interval: float = POLL_INTERVAL
    long_poll_timeout: int = TELEGRAM_LONG_POLL_TIMEOUT
    status_log_interval: float = STATUS_LOG_INTERVAL
    max_attempts: int = MAX_ATTEMPTS
    backoff_base: float = BACKOFF_BASE
    max_backoff: float = MAX_BACKOFF
    max_chars_per_item: int = MAX_CHARS_PER_ITEM
    attention_file: Path | None = None
    dashboard_enabled: bool = False
    dashboard_pin: bool = False
    dashboard_alerts: bool = True
    dashboard_interval: float = DEFAULT_DASHBOARD_POLL_INTERVAL
    tracker_url: str = ""
    tracker_public_url: str = attention.DEFAULT_TRACKER_PUBLIC_URL
    tracker_timeout: float = DEFAULT_TRACKER_TIMEOUT

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        env = dict(os.environ)
        secrets_file = Path(
            env.get("ASSISTANT_SECRETS_FILE") or DEFAULT_SECRETS_FILE
        )
        file_values = load_env_file(secrets_file)

        def get(*names: str, default: str = "") -> str:
            for name in names:
                value = env.get(name)
                if value:
                    return value.strip()
            for name in names:
                value = file_values.get(name)
                if value:
                    return value.strip()
            return default

        telegram_token = get("TELEGRAM_BOT_TOKEN")
        mcp_token = get("T3_MCP_TOKEN")
        owner_id = get("T3_CHAT_OWNER_ID", "TELEGRAM_OWNER_ID", "OWNER_ID")
        mcp_url = get("T3_MCP_URL")
        thread_id = get("T3_THREAD_ID")

        missing = [
            name
            for name, value in (
                ("TELEGRAM_BOT_TOKEN", telegram_token),
                ("T3_MCP_TOKEN", mcp_token),
                ("OWNER_ID", owner_id),
                ("T3_MCP_URL", mcp_url),
                ("T3_THREAD_ID", thread_id),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                "missing required configuration: " + ", ".join(missing)
            )
        if not owner_id.isdigit() or owner_id == "0":
            raise ValueError("OWNER_ID must be a positive Telegram user id")

        state_file = get(
            "T3_CHAT_BRIDGE_STATE_FILE",
            default=str(
                Path(
                    env.get("ASSISTANT_STATE_DIR")
                    or "/var/lib/telegram-assistant/agents/assistant/workspace/state"
                )
                / "t3-chat-bridge.json"
            ),
        )
        state_path = Path(state_file)
        attention_file = get(
            "T3_CHAT_BRIDGE_ATTENTION_FILE",
            "ATTENTION_STATE_FILE",
            default=str(state_path.parent / attention.STATE_FILE),
        )
        health_file = get(
            "T3_CHAT_BRIDGE_HEALTH_FILE", default=DEFAULT_HEALTH_FILE
        )
        poll_interval = max(
            0.25,
            _as_float(
                get("T3_CHAT_BRIDGE_POLL_INTERVAL", default=str(POLL_INTERVAL)),
                POLL_INTERVAL,
            ),
        )
        long_poll_timeout = max(
            0,
            _as_int(
                get(
                    "T3_CHAT_BRIDGE_TELEGRAM_TIMEOUT",
                    default=str(TELEGRAM_LONG_POLL_TIMEOUT),
                ),
                TELEGRAM_LONG_POLL_TIMEOUT,
            ),
        )
        status_log_interval = max(
            1.0,
            _as_float(
                get(
                    "T3_CHAT_BRIDGE_STATUS_LOG_INTERVAL",
                    default=str(STATUS_LOG_INTERVAL),
                ),
                STATUS_LOG_INTERVAL,
            ),
        )
        dashboard_interval = max(
            0.25,
            _as_float(
                get(
                    "T3_CHAT_BRIDGE_DASHBOARD_INTERVAL",
                    default=str(DEFAULT_DASHBOARD_POLL_INTERVAL),
                ),
                DEFAULT_DASHBOARD_POLL_INTERVAL,
            ),
        )
        tracker_timeout = max(
            1.0,
            _as_float(
                get(
                    "T3_CHAT_BRIDGE_TRACKER_TIMEOUT",
                    "ATTENTION_TRACKER_TIMEOUT",
                    default=str(DEFAULT_TRACKER_TIMEOUT),
                ),
                DEFAULT_TRACKER_TIMEOUT,
            ),
        )
        return cls(
            telegram_token=telegram_token,
            owner_id=owner_id,
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            thread_id=thread_id,
            state_file=state_path,
            health_file=Path(health_file),
            telegram_api_base=get(
                "TELEGRAM_API_BASE", default=DEFAULT_TELEGRAM_API_BASE
            ),
            poll_interval=poll_interval,
            long_poll_timeout=long_poll_timeout,
            status_log_interval=status_log_interval,
            attention_file=Path(attention_file),
            dashboard_enabled=_as_bool(
                get(
                    "T3_BRIDGE_DASHBOARD_ENABLED",
                    "T3_CHAT_BRIDGE_DASHBOARD",
                    default="0",
                ),
                False,
            ),
            dashboard_pin=_as_bool(
                get(
                    "T3_BRIDGE_DASHBOARD_PIN",
                    "T3_CHAT_BRIDGE_DASHBOARD_PIN",
                    default="0",
                ),
                False,
            ),
            dashboard_alerts=_as_bool(
                get("T3_CHAT_BRIDGE_ATTENTION_ALERTS", default="1"), True
            ),
            dashboard_interval=dashboard_interval,
            tracker_url=get(
                "ATTENTION_TRACKER_URL",
                "T3_CHAT_BRIDGE_TRACKER_URL",
                default="",
            ),
            tracker_public_url=get(
                "ATTENTION_TRACKER_PUBLIC_URL",
                default=attention.DEFAULT_TRACKER_PUBLIC_URL,
            ),
            tracker_timeout=tracker_timeout,
        )


class StateStore:
    """Small thread-safe JSON state store with atomic persistence."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data = self._load()

    @staticmethod
    def _default() -> dict[str, Any]:
        return {
            "version": 1,
            "telegram_offset": 0,
            "outbound_thread_id": None,
            "outbound_cursor": None,
            "seen_item_ids": [],
            "active_channel": DEFAULT_ACTIVE_CHANNEL,
            "bridge_message_ids": [],
            "bridge_run_ids": [],
            "dashboard_message_id": None,
            "dashboard_last_hash": None,
            "sent_messages": [],
            "card_messages": {},
            "exchange_messages": [],
            "settled_messages": [],
            "callback_tokens": {},
            "dismissals": {},
        }

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._default()
        except (OSError, ValueError) as error:
            log_event(
                "state_load_error",
                path=str(self.path),
                error=type(error).__name__,
            )
            return self._default()
        if not isinstance(raw, dict):
            return self._default()
        data = self._default()
        data["telegram_offset"] = max(
            0, _as_int(raw.get("telegram_offset"), 0)
        )
        thread_id = raw.get("outbound_thread_id")
        data["outbound_thread_id"] = (
            thread_id if isinstance(thread_id, str) and thread_id else None
        )
        cursor = raw.get("outbound_cursor")
        data["outbound_cursor"] = (
            cursor
            if isinstance(cursor, int) and not isinstance(cursor, bool)
            else None
        )
        seen = raw.get("seen_item_ids")
        if isinstance(seen, list):
            data["seen_item_ids"] = [
                item for item in seen if isinstance(item, str)
            ][-MAX_SEEN_ITEM_IDS:]
        active_channel = raw.get("active_channel")
        if isinstance(active_channel, str) and active_channel in ACTIVE_CHANNELS:
            data["active_channel"] = active_channel
        bridge_message_ids = raw.get("bridge_message_ids")
        if isinstance(bridge_message_ids, list):
            data["bridge_message_ids"] = [
                item for item in bridge_message_ids if isinstance(item, str) and item
            ][-MAX_BRIDGE_IDS:]
        bridge_run_ids = raw.get("bridge_run_ids")
        if isinstance(bridge_run_ids, list):
            data["bridge_run_ids"] = [
                item for item in bridge_run_ids if isinstance(item, str) and item
            ][-MAX_BRIDGE_IDS:]
        dashboard_id = raw.get("dashboard_message_id")
        if (
            isinstance(dashboard_id, int)
            and not isinstance(dashboard_id, bool)
            and dashboard_id > 0
        ):
            data["dashboard_message_id"] = dashboard_id
        dashboard_hash = raw.get("dashboard_last_hash")
        if isinstance(dashboard_hash, str) and dashboard_hash:
            data["dashboard_last_hash"] = dashboard_hash
        sent_messages = raw.get("sent_messages")
        if isinstance(sent_messages, list):
            tracked: list[dict[str, Any]] = []
            for entry in sent_messages:
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                sent_at = entry.get("sent_at")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                if not isinstance(sent_at, (int, float)) or isinstance(
                    sent_at, bool
                ):
                    continue
                tracked.append(
                    {
                        "message_id": message_id,
                        "sent_at": float(sent_at),
                    }
                )
            data["sent_messages"] = tracked[-MAX_TRACKED_SENT_MESSAGES:]
        raw_cards = raw.get("card_messages")
        if isinstance(raw_cards, dict):
            cards: dict[str, dict[str, Any]] = {}
            for key, entry in raw_cards.items():
                if not isinstance(key, str) or not key or len(key) > 260:
                    continue
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                sent_at = entry.get("sent_at")
                content_hash = entry.get("content_hash")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                if (
                    not isinstance(sent_at, (int, float))
                    or isinstance(sent_at, bool)
                ):
                    continue
                if not isinstance(content_hash, str) or not content_hash:
                    continue
                kind = entry.get("kind")
                if kind not in {
                    attention.CARD_STATUS_KEY,
                    attention.CARD_BOUNTY_KEY,
                    "item",
                }:
                    if key == attention.CARD_STATUS_KEY:
                        kind = attention.CARD_STATUS_KEY
                    elif key == attention.CARD_BOUNTY_KEY:
                        kind = attention.CARD_BOUNTY_KEY
                    elif key.startswith(attention.CARD_ITEM_PREFIX):
                        kind = "item"
                    else:
                        continue
                normalized: dict[str, Any] = {
                    "message_id": message_id,
                    "content_hash": content_hash,
                    "sent_at": float(sent_at),
                    "kind": kind,
                }
                if kind == "item":
                    item_id = entry.get("item_id")
                    if not isinstance(item_id, str) or not item_id:
                        if key.startswith(attention.CARD_ITEM_PREFIX):
                            item_id = key[len(attention.CARD_ITEM_PREFIX) :]
                        else:
                            continue
                    token = entry.get("token")
                    if not isinstance(token, str) or not token:
                        token = attention.item_callback_token(item_id)
                    normalized["item_id"] = item_id
                    normalized["token"] = token
                cards[key] = normalized
            if len(cards) > MAX_CARD_MESSAGES:
                protected = {
                    attention.CARD_STATUS_KEY,
                    attention.CARD_BOUNTY_KEY,
                }
                removable = [
                    key for key in cards if key not in protected
                ]
                for drop_key in removable[
                    : len(cards) - MAX_CARD_MESSAGES
                ]:
                    cards.pop(drop_key, None)
            data["card_messages"] = cards
        raw_exchange = raw.get("exchange_messages")
        if isinstance(raw_exchange, list):
            exchange_entries: list[dict[str, Any]] = []
            for entry in raw_exchange:
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                sent_at = entry.get("sent_at")
                direction = entry.get("direction")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                if (
                    not isinstance(sent_at, (int, float))
                    or isinstance(sent_at, bool)
                ):
                    continue
                if direction not in {"in", "out"}:
                    direction = "out"
                exchange_entries.append(
                    {
                        "message_id": message_id,
                        "sent_at": float(sent_at),
                        "direction": direction,
                    }
                )
            deduped: dict[int, dict[str, Any]] = {}
            for entry in exchange_entries:
                deduped[entry["message_id"]] = entry
            data["exchange_messages"] = list(deduped.values())[
                -MAX_EXCHANGE_MESSAGES:
            ]
        raw_settled = raw.get("settled_messages")
        if isinstance(raw_settled, list):
            settled_entries: list[dict[str, Any]] = []
            for entry in raw_settled:
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                token = entry.get("token")
                sent_at = entry.get("sent_at")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                if (
                    not isinstance(token, str)
                    or not token
                    or len(token) > 48
                ):
                    continue
                if (
                    not isinstance(sent_at, (int, float))
                    or isinstance(sent_at, bool)
                ):
                    continue
                settled_entries.append(
                    {
                        "message_id": message_id,
                        "token": token,
                        "sent_at": float(sent_at),
                    }
                )
            data["settled_messages"] = settled_entries[
                -MAX_SETTLED_MESSAGES:
            ]
        raw_tokens = raw.get("callback_tokens")
        if isinstance(raw_tokens, dict):
            tokens: dict[str, str] = {}
            for token, item_id in raw_tokens.items():
                if (
                    isinstance(token, str)
                    and token
                    and isinstance(item_id, str)
                    and item_id
                ):
                    tokens[token] = item_id
            data["callback_tokens"] = dict(
                list(tokens.items())[-MAX_CALLBACK_TOKENS:]
            )
        raw_dismissals = raw.get("dismissals")
        if isinstance(raw_dismissals, dict):
            dismissals: dict[str, dict[str, Any]] = {}
            for item_id, entry in raw_dismissals.items():
                if not isinstance(item_id, str) or not item_id:
                    continue
                if isinstance(entry, str):
                    fingerprint = entry
                    dismissed_at = 0.0
                    source = ""
                    item_created_at = ""
                elif isinstance(entry, dict):
                    fingerprint = entry.get("fingerprint")
                    raw_at = entry.get("dismissed_at")
                    dismissed_at = (
                        float(raw_at)
                        if isinstance(raw_at, (int, float))
                        and not isinstance(raw_at, bool)
                        else 0.0
                    )
                    source = str(entry.get("source") or "")[:120]
                    raw_created = entry.get("item_created_at")
                    item_created_at = (
                        raw_created[:120]
                        if isinstance(raw_created, str)
                        else ""
                    )
                else:
                    continue
                if not isinstance(fingerprint, str) or not fingerprint:
                    continue
                parsed_dismissal = {
                    "fingerprint": fingerprint,
                    "dismissed_at": dismissed_at,
                    "source": source,
                }
                if item_created_at:
                    parsed_dismissal["item_created_at"] = item_created_at
                dismissals[item_id] = parsed_dismissal
            data["dismissals"] = dict(
                list(dismissals.items())[-MAX_DISMISSALS:]
            )
        return data

    def _save_locked(self) -> None:
        atomic_write_json(self.path, self._data)

    def _append_bounded_id_locked(self, key: str, value: Any) -> None:
        if not isinstance(value, str) or not value:
            return
        ids = [
            item
            for item in self._data.get(key, [])
            if isinstance(item, str) and item and item != value
        ]
        ids.append(value)
        self._data[key] = ids[-MAX_BRIDGE_IDS:]

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def active_channel(self) -> str:
        with self._lock:
            channel = self._data.get("active_channel")
            return channel if channel in ACTIVE_CHANNELS else DEFAULT_ACTIVE_CHANNEL

    def set_active_channel(self, channel: str) -> bool:
        if channel not in ACTIVE_CHANNELS:
            raise ValueError(f"invalid active_channel: {channel!r}")
        with self._lock:
            previous = self._data.get("active_channel")
            if previous not in ACTIVE_CHANNELS:
                previous = DEFAULT_ACTIVE_CHANNEL
            if previous == channel:
                return False
            self._data["active_channel"] = channel
            self._save_locked()
            return True

    def record_bridge_inbound(
        self, message_id: str | None = None, run_id: str | None = None
    ) -> bool:
        with self._lock:
            previous = self._data.get("active_channel")
            if previous not in ACTIVE_CHANNELS:
                previous = DEFAULT_ACTIVE_CHANNEL
            self._append_bounded_id_locked("bridge_message_ids", message_id)
            self._append_bounded_id_locked("bridge_run_ids", run_id)
            self._data["active_channel"] = "telegram"
            self._save_locked()
            return previous != "telegram"

    def is_bridge_originated(self, item: dict[str, Any]) -> bool:
        client_request_id = item.get("clientRequestId")
        if isinstance(client_request_id, str) and client_request_id.startswith("tg-"):
            return True
        with self._lock:
            bridge_message_ids = set(self._data.get("bridge_message_ids", []))
            bridge_run_ids = set(self._data.get("bridge_run_ids", []))
        for field in ("id", "itemId", "messageId"):
            value = item.get(field)
            if isinstance(value, str) and value and value in bridge_message_ids:
                return True
        run_id = item.get("runId")
        if isinstance(run_id, str) and run_id and run_id in bridge_run_ids:
            return True
        return False

    def telegram_offset(self) -> int:
        with self._lock:
            return int(self._data["telegram_offset"])

    def set_telegram_offset(self, offset: int) -> None:
        with self._lock:
            self._data["telegram_offset"] = max(0, int(offset))
            self._save_locked()

    def outbound_cursor(self, thread_id: str) -> int | None:
        with self._lock:
            if self._data.get("outbound_thread_id") != thread_id:
                return None
            cursor = self._data.get("outbound_cursor")
            return cursor if isinstance(cursor, int) else None

    def seed_outbound(self, thread_id: str, cursor: int) -> None:
        with self._lock:
            previous_thread = self._data.get("outbound_thread_id")
            self._data["outbound_thread_id"] = thread_id
            self._data["outbound_cursor"] = int(cursor)
            self._data["seen_item_ids"] = []
            if previous_thread is not None:
                self._data["active_channel"] = DEFAULT_ACTIVE_CHANNEL
                self._data["bridge_message_ids"] = []
                self._data["bridge_run_ids"] = []
            elif self._data.get("active_channel") not in ACTIVE_CHANNELS:
                self._data["active_channel"] = DEFAULT_ACTIVE_CHANNEL
            self._save_locked()

    def is_seen(self, item_id: str) -> bool:
        with self._lock:
            return item_id in self._data.get("seen_item_ids", [])

    def advance_outbound(
        self, thread_id: str, position: int, item_id: str | None = None
    ) -> None:
        with self._lock:
            if self._data.get("outbound_thread_id") != thread_id:
                raise ValueError("outbound thread changed while advancing cursor")
            current = self._data.get("outbound_cursor")
            cursor = (
                int(position)
                if current is None
                else max(int(current), int(position))
            )
            self._data["outbound_cursor"] = cursor
            if item_id:
                seen = [
                    item
                    for item in self._data.get("seen_item_ids", [])
                    if item != item_id
                ]
                seen.append(item_id)
                self._data["seen_item_ids"] = seen[-MAX_SEEN_ITEM_IDS:]
            self._save_locked()

    def dashboard_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "message_id": self._data.get("dashboard_message_id"),
                "last_hash": self._data.get("dashboard_last_hash"),
            }

    def set_dashboard_message(
        self, message_id: int | None, content_hash: str | None
    ) -> None:
        with self._lock:
            valid_id = (
                message_id
                if isinstance(message_id, int)
                and not isinstance(message_id, bool)
                and message_id > 0
                else None
            )
            self._data["dashboard_message_id"] = valid_id
            self._data["dashboard_last_hash"] = (
                content_hash if isinstance(content_hash, str) and content_hash else None
            )
            self._save_locked()

    def clear_dashboard(self) -> None:
        self.set_dashboard_message(None, None)

    def card_messages(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("card_messages", {}))

    def set_card_message(
        self,
        key: str,
        *,
        message_id: int,
        content_hash: str,
        sent_at: float,
        kind: str,
        item_id: str | None = None,
        token: str | None = None,
        track_dashboard: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(key, str) or not key:
            raise ValueError("card key is required")
        if (
            not isinstance(message_id, int)
            or isinstance(message_id, bool)
            or message_id <= 0
        ):
            raise ValueError("message_id must be a positive integer")
        if kind not in {
            attention.CARD_STATUS_KEY,
            attention.CARD_BOUNTY_KEY,
            "item",
        }:
            raise ValueError(f"invalid card kind: {kind!r}")
        if not isinstance(content_hash, str) or not content_hash:
            raise ValueError("content_hash is required")
        entry: dict[str, Any] = {
            "message_id": message_id,
            "content_hash": content_hash,
            "sent_at": float(sent_at),
            "kind": kind,
        }
        if kind == "item":
            normalized_id = str(item_id or "").strip()
            if not normalized_id:
                if key.startswith(attention.CARD_ITEM_PREFIX):
                    normalized_id = key[len(attention.CARD_ITEM_PREFIX) :]
                else:
                    raise ValueError("item_id is required for item cards")
            normalized_token = str(token or "").strip() or (
                attention.item_callback_token(normalized_id)
            )
            entry["item_id"] = normalized_id
            entry["token"] = normalized_token
        with self._lock:
            cards = self._data.setdefault("card_messages", {})
            cards[key] = entry
            if len(cards) > MAX_CARD_MESSAGES:
                protected = {
                    attention.CARD_STATUS_KEY,
                    attention.CARD_BOUNTY_KEY,
                }
                removable = [
                    card_key
                    for card_key in cards
                    if card_key not in protected
                ]
                for drop_key in removable[
                    : len(cards) - MAX_CARD_MESSAGES
                ]:
                    cards.pop(drop_key, None)
            if kind == "item" and entry.get("token") and entry.get("item_id"):
                self._remember_callback_token_locked(
                    entry["token"], entry["item_id"]
                )
            if track_dashboard and key == attention.CARD_STATUS_KEY:
                self._data["dashboard_message_id"] = message_id
                self._data["dashboard_last_hash"] = content_hash
            self._save_locked()
            return copy.deepcopy(entry)

    def remove_card_message(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            cards = self._data.setdefault("card_messages", {})
            removed = cards.pop(key, None)
            if removed is None:
                return None
            if key == attention.CARD_STATUS_KEY:
                self._data["dashboard_message_id"] = None
                self._data["dashboard_last_hash"] = None
            self._save_locked()
            return copy.deepcopy(removed)

    def clear_card_messages(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            removed = copy.deepcopy(
                self._data.get("card_messages", {})
            )
            changed = bool(removed) or bool(
                self._data.get("dashboard_message_id")
            ) or bool(self._data.get("dashboard_last_hash"))
            self._data["card_messages"] = {}
            self._data["dashboard_message_id"] = None
            self._data["dashboard_last_hash"] = None
            if changed:
                self._save_locked()
            return removed

    def _remember_callback_token_locked(
        self, token: str, item_id: str
    ) -> None:
        tokens = self._data.setdefault("callback_tokens", {})
        if tokens.get(token) == item_id:
            return
        tokens[token] = item_id
        if len(tokens) > MAX_CALLBACK_TOKENS:
            for drop_token in list(tokens.keys())[
                : len(tokens) - MAX_CALLBACK_TOKENS
            ]:
                tokens.pop(drop_token, None)

    def remember_callback_token(self, token: str, item_id: str) -> None:
        if not isinstance(token, str) or not token:
            return
        if not isinstance(item_id, str) or not item_id:
            return
        with self._lock:
            before = self._data.setdefault("callback_tokens", {}).get(token)
            if before == item_id:
                return
            self._remember_callback_token_locked(token, item_id)
            self._save_locked()

    def callback_token_item(self, token: str) -> str | None:
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            mapped = self._data.get("callback_tokens", {}).get(token)
            if isinstance(mapped, str) and mapped:
                return mapped
            for entry in self._data.get("card_messages", {}).values():
                if isinstance(entry, dict) and entry.get("token") == token:
                    item_id = entry.get("item_id")
                    if isinstance(item_id, str) and item_id:
                        return item_id
        return None

    def dismissals(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("dismissals", {}))

    def set_dismissal(
        self,
        item_id: str,
        fingerprint: str,
        *,
        dismissed_at: float,
        source: str = "",
        item_created_at: str = "",
    ) -> None:
        normalized_id = str(item_id or "").strip()
        if not normalized_id:
            raise ValueError("item_id is required")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("fingerprint is required")
        with self._lock:
            entries = self._data.setdefault("dismissals", {})
            entry = {
                "fingerprint": fingerprint,
                "dismissed_at": float(dismissed_at),
                "source": str(source or "")[:120],
            }
            created = str(item_created_at or "")[:120]
            if created:
                entry["item_created_at"] = created
            entries[normalized_id] = entry
            if len(entries) > MAX_DISMISSALS:
                ordered = sorted(
                    entries.items(),
                    key=lambda pair: float(
                        pair[1].get("dismissed_at", 0.0)
                    ),
                )
                for drop_id, _ in ordered[
                    : len(entries) - MAX_DISMISSALS
                ]:
                    entries.pop(drop_id, None)
            self._save_locked()

    def remove_dismissal(self, item_id: str) -> bool:
        with self._lock:
            entries = self._data.setdefault("dismissals", {})
            if entries.pop(str(item_id or ""), None) is None:
                return False
            self._save_locked()
            return True

    def record_sent_messages(
        self,
        message_ids: Any,
        *,
        sent_at: float | None = None,
    ) -> None:
        if isinstance(message_ids, int) and not isinstance(message_ids, bool):
            values = [message_ids]
        else:
            try:
                values = list(message_ids or [])
            except TypeError:
                values = []
        incoming = [
            value
            for value in values
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        ]
        if not incoming:
            return
        timestamp = time.time() if sent_at is None else float(sent_at)
        with self._lock:
            incoming_set = set(incoming)
            entries = [
                entry
                for entry in self._data.get("sent_messages", [])
                if isinstance(entry, dict)
                and entry.get("message_id") not in incoming_set
            ]
            for message_id in incoming:
                entries.append(
                    {"message_id": message_id, "sent_at": timestamp}
                )
            self._data["sent_messages"] = entries[-MAX_TRACKED_SENT_MESSAGES:]
            self._save_locked()

    def sent_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("sent_messages", []))

    def clear_sent_messages(self) -> None:
        with self._lock:
            self._data["sent_messages"] = []
            self._save_locked()

    def record_exchange_messages(
        self,
        message_ids: Any,
        *,
        direction: str,
        sent_at: float | None = None,
    ) -> None:
        if direction not in {"in", "out"}:
            raise ValueError(f"invalid exchange direction: {direction!r}")
        if isinstance(message_ids, int) and not isinstance(message_ids, bool):
            values = [message_ids]
        else:
            try:
                values = list(message_ids or [])
            except TypeError:
                values = []
        incoming = [
            value
            for value in values
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        ]
        if not incoming:
            return
        timestamp = time.time() if sent_at is None else float(sent_at)
        with self._lock:
            incoming_set = set(incoming)
            entries = [
                entry
                for entry in self._data.get("exchange_messages", [])
                if isinstance(entry, dict)
                and entry.get("message_id") not in incoming_set
            ]
            for message_id in incoming:
                entries.append(
                    {
                        "message_id": message_id,
                        "sent_at": timestamp,
                        "direction": direction,
                    }
                )
            self._data["exchange_messages"] = entries[
                -MAX_EXCHANGE_MESSAGES:
            ]
            self._save_locked()

    def exchange_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("exchange_messages", []))

    def clear_exchange_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            removed = copy.deepcopy(
                self._data.get("exchange_messages", [])
            )
            if removed:
                self._data["exchange_messages"] = []
                self._save_locked()
            return removed

    def add_settled_message(
        self, message_id: int, token: str, *, sent_at: float
    ) -> dict[str, Any]:
        if (
            not isinstance(message_id, int)
            or isinstance(message_id, bool)
            or message_id <= 0
        ):
            raise ValueError("message_id must be a positive integer")
        if not isinstance(token, str) or not token or len(token) > 48:
            raise ValueError("valid token is required")
        entry = {
            "message_id": message_id,
            "token": token,
            "sent_at": float(sent_at),
        }
        with self._lock:
            entries = [
                existing
                for existing in self._data.get("settled_messages", [])
                if isinstance(existing, dict)
                and existing.get("message_id") != message_id
                and existing.get("token") != token
            ]
            entries.append(entry)
            self._data["settled_messages"] = entries[
                -MAX_SETTLED_MESSAGES:
            ]
            self._save_locked()
            return copy.deepcopy(entry)

    def settled_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("settled_messages", []))

    def remove_settled_messages(self, message_ids: Any) -> None:
        if isinstance(message_ids, int) and not isinstance(message_ids, bool):
            values = [message_ids]
        else:
            try:
                values = list(message_ids or [])
            except TypeError:
                values = []
        targets = {
            value
            for value in values
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        }
        if not targets:
            return
        with self._lock:
            entries = self._data.get("settled_messages", [])
            filtered = [
                entry
                for entry in entries
                if isinstance(entry, dict)
                and entry.get("message_id") not in targets
            ]
            if len(filtered) != len(entries):
                self._data["settled_messages"] = filtered
                self._save_locked()

    def clear_settled_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            removed = copy.deepcopy(
                self._data.get("settled_messages", [])
            )
            if removed:
                self._data["settled_messages"] = []
                self._save_locked()
            return removed

    def remove_sent_messages(self, message_ids: Any) -> None:
        if isinstance(message_ids, int) and not isinstance(message_ids, bool):
            values = [message_ids]
        else:
            try:
                values = list(message_ids or [])
            except TypeError:
                values = []
        targets = {
            value
            for value in values
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        }
        if not targets:
            return
        with self._lock:
            entries = self._data.get("sent_messages", [])
            filtered = [
                entry
                for entry in entries
                if isinstance(entry, dict)
                and entry.get("message_id") not in targets
            ]
            if len(filtered) != len(entries):
                self._data["sent_messages"] = filtered
                self._save_locked()


class TelegramError(Exception):
    def __init__(
        self,
        method: str,
        *,
        code: int | None = None,
        description: str = "",
        retry_after: float | None = None,
    ):
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after
        suffix = f" ({code})" if code is not None else ""
        super().__init__(f"Telegram {method} failed{suffix}")

    @property
    def permanent(self) -> bool:
        return self.code in {400, 401, 403, 404}

    @property
    def transient(self) -> bool:
        return self.code is None or self.code == 429 or self.code >= 500


class MCPError(Exception):
    def __init__(
        self,
        *,
        status: int | None = None,
        message: str = "",
        transient: bool = False,
        session_invalid: bool = False,
    ):
        self.status = status
        self.message = message[:300]
        self.transient = transient
        self.session_invalid = session_invalid
        super().__init__(
            f"MCP request failed{f' (HTTP {status})' if status else ''}"
        )


class MCPToolError(MCPError):
    def __init__(self, tool: str, message: str):
        self.tool = tool
        super().__init__(
            status=None, message=message or f"{tool} returned an error"
        )


class MediaRejectedError(Exception):
    def __init__(self, reason: str, reply_text: str):
        self.reason = reason
        self.reply_text = reply_text
        super().__init__(reason)


@dataclass(frozen=True)
class InboundMedia:
    kind: str
    file_id: str
    file_name: str
    mime_type: str
    file_size: int | None = None
    duration: int | None = None
    caption: str = ""


def _normalize_mime_type(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


def _infer_mime_from_name(name: str) -> str:
    ext = Path(name).suffix.lower()
    return _EXT_TO_MIME.get(ext, "")


def _sanitize_filename(name: Any, fallback: str) -> str:
    if not isinstance(name, str):
        return fallback
    cleaned = name.replace("\\", "/").split("/")[-1]
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned).strip()
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if len(cleaned) > 180:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 16:
            cleaned = stem[: 180 - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:180]
    return cleaned


def _sanitize_telegram_file_path(file_path: Any) -> str:
    if not isinstance(file_path, str):
        raise TelegramError(
            "getFile", code=400, description="missing file_path"
        )
    cleaned = file_path.strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned or "://" in cleaned:
        raise TelegramError(
            "getFile", code=400, description="invalid file_path"
        )
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        raise TelegramError(
            "getFile", code=400, description="empty file_path"
        )
    segments = cleaned.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise TelegramError(
            "getFile", code=400, description="invalid file_path"
        )
    return "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in segments)


def _optional_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _trim_caption(message: dict[str, Any]) -> str:
    raw = message.get("caption")
    if not isinstance(raw, str):
        return ""
    return raw.strip()[:T3_MAX_MESSAGE_CHARS]


def extract_supported_media(
    message: dict[str, Any], update_id: int
) -> InboundMedia | None:
    caption = _trim_caption(message)

    photos = message.get("photo")
    if isinstance(photos, list):
        candidates = [
            (index, item)
            for index, item in enumerate(photos)
            if isinstance(item, dict)
            and isinstance(item.get("file_id"), str)
            and item.get("file_id")
        ]
        if candidates:
            _, best = max(
                candidates,
                key=lambda pair: (
                    (_optional_nonneg_int(pair[1].get("width")) or 0)
                    * (_optional_nonneg_int(pair[1].get("height")) or 0),
                    _optional_nonneg_int(pair[1].get("file_size")) or 0,
                    pair[0],
                ),
            )
            return InboundMedia(
                kind="photo",
                file_id=best["file_id"],
                file_name=f"telegram-photo-{update_id}.jpg",
                mime_type="image/jpeg",
                file_size=_optional_nonneg_int(best.get("file_size")),
                caption=caption,
            )

    document = message.get("document")
    if (
        isinstance(document, dict)
        and isinstance(document.get("file_id"), str)
        and document.get("file_id")
    ):
        file_name = _sanitize_filename(
            document.get("file_name"), f"file-{update_id}"
        )
        mime_type = (
            _normalize_mime_type(document.get("mime_type"))
            or _infer_mime_from_name(file_name)
            or "application/octet-stream"
        )
        return InboundMedia(
            kind="document",
            file_id=document["file_id"],
            file_name=file_name,
            mime_type=mime_type,
            file_size=_optional_nonneg_int(document.get("file_size")),
            caption=caption,
        )

    voice = message.get("voice")
    if (
        isinstance(voice, dict)
        and isinstance(voice.get("file_id"), str)
        and voice.get("file_id")
    ):
        mime_type = _normalize_mime_type(voice.get("mime_type")) or "audio/ogg"
        ext = _MIME_TO_EXT.get(mime_type, ".ogg")
        return InboundMedia(
            kind="voice",
            file_id=voice["file_id"],
            file_name=f"voice-{update_id}{ext}",
            mime_type=mime_type,
            file_size=_optional_nonneg_int(voice.get("file_size")),
            duration=_optional_nonneg_int(voice.get("duration")),
            caption=caption,
        )

    audio = message.get("audio")
    if (
        isinstance(audio, dict)
        and isinstance(audio.get("file_id"), str)
        and audio.get("file_id")
    ):
        mime_type = _normalize_mime_type(audio.get("mime_type"))
        raw_name = audio.get("file_name")
        if not mime_type and isinstance(raw_name, str):
            mime_type = _infer_mime_from_name(raw_name)
        mime_type = mime_type or "audio/mpeg"
        ext = _MIME_TO_EXT.get(mime_type, ".mp3")
        file_name = _sanitize_filename(raw_name, f"audio-{update_id}{ext}")
        return InboundMedia(
            kind="audio",
            file_id=audio["file_id"],
            file_name=file_name,
            mime_type=mime_type,
            file_size=_optional_nonneg_int(audio.get("file_size")),
            duration=_optional_nonneg_int(audio.get("duration")),
            caption=caption,
        )

    return None


def _refine_media_metadata(
    media: InboundMedia, file_path: str
) -> tuple[str, str]:
    file_name = media.file_name
    mime_type = media.mime_type
    path_ext = Path(file_path).suffix.lower()
    if media.kind == "photo" and path_ext:
        inferred = _EXT_TO_MIME.get(path_ext, "")
        if inferred in ALLOWED_IMAGE_MIME_TYPES:
            mime_type = inferred
            file_name = str(Path(file_name).with_suffix(path_ext))
    elif (
        media.kind == "document"
        and mime_type == "application/octet-stream"
        and path_ext
    ):
        inferred = _EXT_TO_MIME.get(path_ext, "")
        if inferred:
            mime_type = inferred
        if not Path(file_name).suffix and re.fullmatch(
            r"\.[a-z0-9]{1,12}", path_ext
        ):
            file_name = f"{file_name}{path_ext}"
    return file_name, mime_type


def resolve_attachment_type(
    kind: str, mime_type: str, size_bytes: int
) -> str:
    mime = _normalize_mime_type(mime_type)
    if (
        kind in {"photo", "document"}
        and mime in ALLOWED_IMAGE_MIME_TYPES
        and 1 <= size_bytes <= T3_MAX_IMAGE_BYTES
    ):
        return "image"
    return "file"


def default_media_message(kind: str, file_name: str, caption: str) -> str:
    if caption:
        return caption[:T3_MAX_MESSAGE_CHARS]
    if kind == "photo":
        return "[Photo sent from Telegram]"
    if kind == "document":
        return f"[File sent from Telegram: {file_name}]"
    if kind == "voice":
        return "[Voice note sent from Telegram]"
    if kind == "audio":
        return "[Audio sent from Telegram]"
    return "[File sent from Telegram]"


def resolve_upload_url(mcp_url: str, prepared: dict[str, Any]) -> str:
    mcp_parts = urllib.parse.urlsplit(mcp_url)
    if mcp_parts.scheme not in {"http", "https"} or not mcp_parts.netloc:
        raise MCPError(
            status=None,
            message="invalid MCP URL origin",
            transient=False,
        )
    relative_url = prepared.get("relativeUrl")
    if (
        isinstance(relative_url, str)
        and relative_url.startswith("/")
        and not relative_url.startswith("//")
    ):
        return f"{mcp_parts.scheme}://{mcp_parts.netloc}{relative_url}"
    upload_url = prepared.get("uploadUrl")
    if isinstance(upload_url, str) and upload_url:
        upload_parts = urllib.parse.urlsplit(upload_url)
        if (
            upload_parts.scheme in {"http", "https"}
            and upload_parts.netloc
        ):
            return upload_url
    raise MCPError(
        status=None,
        message="prepare_upload returned no usable upload URL",
        transient=False,
    )


def _utf16_units(character: str) -> int:
    return 2 if ord(character) > 0xFFFF else 1


def utf16_len(text: str) -> int:
    return sum(_utf16_units(character) for character in text)


def _split_text_segments(
    text: str, limit: int = TELEGRAM_MAX_UTF16
) -> list[tuple[int, int, int, int]]:
    """Return ``(start, end, start_u16, end_u16)`` slices within ``limit``.

    Prefers a newline boundary, then a space boundary, before a hard cut.  The
    boundary character stays with the earlier chunk, so joining slices restores
    the original text exactly.
    """
    if limit < 2:
        raise ValueError("limit must be at least 2 UTF-16 code units")
    segments: list[tuple[int, int, int, int]] = []
    n = len(text)
    start = 0
    start_u16 = 0
    min_boundary = max(1, min(64, limit // 4))
    while start < n:
        u16 = 0
        index = start
        last_break: tuple[int, int] | None = None
        while index < n:
            units = _utf16_units(text[index])
            if u16 + units > limit:
                break
            u16 += units
            index += 1
            if text[index - 1] in "\n ":
                last_break = (index, u16)
        if index >= n:
            end = n
            end_u16 = u16
        elif (
            last_break is not None
            and last_break[0] > start
            and last_break[1] >= min_boundary
        ):
            end, end_u16 = last_break
        else:
            if index == start:
                # A single character can never exceed 2 UTF-16 units.
                index = start + 1
                u16 = _utf16_units(text[start])
            end = index
            end_u16 = u16
        segments.append((start, end, start_u16, start_u16 + end_u16))
        start = end
        start_u16 += end_u16
    return segments


def split_text(text: str, limit: int = TELEGRAM_MAX_UTF16) -> list[str]:
    """Split text into Telegram-safe chunks without losing characters."""
    return [text[start:end] for start, end, _, _ in _split_text_segments(text, limit)]


_FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.*)$")
_BULLET_RE = re.compile(r"^([ \t]*)([-*+])[ \t]+(.*)$")
_BLOCKQUOTE_RE = re.compile(r"^[ \t]{0,3}>[ \t]+(.*)$")
_TRAILING_HEADING_HASH_RE = re.compile(r"[ \t]+#+$")
_HTML_TOKEN_RE = re.compile(
    r"(</[a-zA-Z][a-zA-Z0-9-]*>|"
    r"<[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^>]*)?>|"
    r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);)"
)
_HTML_TAG_NAME_RE = re.compile(r"^</?([a-zA-Z][a-zA-Z0-9-]*)")
_HTML_TAG_STRIP_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^>]*)?>")
_HTML_PARSE_ERROR_MARKERS = (
    "can't parse entities",
    "parse entities",
    "unsupported start tag",
    "unexpected end tag",
    "can't find end tag",
    "entity",
    "invalid html",
)
_SAFE_URL_SCHEMES = ("http://", "https://")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")
_ESCAPABLE_MD_CHARS = frozenset("`*_[]()\\")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _is_word_char(ch: str) -> bool:
    return bool(ch) and bool(_WORD_CHAR_RE.match(ch))


def _strip_tag_pair(html_text: str, tag: str) -> str:
    return re.sub(rf"</?{re.escape(tag)}>", "", html_text)


def _wrap_tag(tag: str, content: str) -> str:
    if not content:
        return ""
    if tag in ("b", "i"):
        content = _strip_tag_pair(content, tag)
    return f"<{tag}>{content}</{tag}>"


def _find_inline_code_end(text: str, start: int, tick_len: int) -> int:
    """Return index of matching backtick run of exact length ``tick_len``, or -1."""
    n = len(text)
    i = start
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            if j - i == tick_len:
                return i
            i = j
        else:
            i += 1
    return -1


def _parse_link_label(text: str, start: int) -> int:
    """Given ``text[start] == '['``, return index of matching ']' or -1."""
    n = len(text)
    i = start + 1
    depth = 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            close = _find_inline_code_end(text, j, j - i)
            if close != -1:
                i = close + (j - i)
                continue
            i = j
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _parse_link_dest(text: str, start: int) -> tuple[str, int] | None:
    """Given ``text[start] == '('``, return ``(url, close_paren_index)`` or None."""
    n = len(text)
    i = start + 1
    while i < n and text[i] in " \t":
        i += 1
    if i >= n:
        return None
    if text[i] == "<":
        end_angle = text.find(">", i + 1)
        if end_angle == -1:
            return None
        url = text[i + 1 : end_angle].strip()
        j = end_angle + 1
    else:
        url_start = i
        paren_depth = 0
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch in " \t\n":
                break
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    break
                paren_depth -= 1
            i += 1
        url = text[url_start:i]
        j = i
    while j < n and text[j] in " \t":
        j += 1
    if j < n and text[j] in "\"'":
        quote = text[j]
        j += 1
        while j < n:
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if text[j] == quote:
                j += 1
                break
            j += 1
        while j < n and text[j] in " \t":
            j += 1
    if j >= n or text[j] != ")":
        return None
    return url, j


def _find_emphasis_end(
    text: str,
    start: int,
    marker: str,
    *,
    word_bounded: bool = False,
) -> int:
    """Find closing emphasis ``marker`` index starting at ``start``, or -1.

    Skips inline code spans and markdown link destinations so delimiters inside
    code or URLs never prematurely close formatting.
    """
    n = len(text)
    mlen = len(marker)
    ch = marker[0]
    inner_double_open = False
    i = start
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            close = _find_inline_code_end(text, j, j - i)
            if close != -1:
                i = close + (j - i)
                continue
            i = j
            continue
        if c == "[":
            label_end = _parse_link_label(text, i)
            if label_end != -1 and label_end + 1 < n and text[label_end + 1] == "(":
                dest = _parse_link_dest(text, label_end + 1)
                if dest is not None:
                    i = dest[1] + 1
                    continue
        if c == ch:
            j = i
            while j < n and text[j] == ch:
                j += 1
            run_len = j - i
            if mlen == 1:
                if run_len == 2:
                    inner_double_open = not inner_double_open
                    i = j
                    continue
                if run_len == 3 and inner_double_open:
                    close_pos = j - 1
                    if close_pos > start and not text[close_pos - 1].isspace():
                        after_ch = text[j] if j < n else ""
                        if not (word_bounded and _is_word_char(after_ch)):
                            return close_pos
                if run_len != 1:
                    i = j
                    continue
            if run_len >= mlen:
                # For '**' inside '**bold and *italic***', prefer the tail of
                # the run so the inner '*' still closes '*italic*'.
                close_pos = j - mlen if (mlen == 2 and run_len == 3) else i
                if close_pos > start and not text[close_pos - 1].isspace():
                    after_ch = text[close_pos + mlen] if close_pos + mlen < n else ""
                    if not (word_bounded and _is_word_char(after_ch)):
                        return close_pos
            i = j
            continue
        i += 1
    return -1


def _consume_bare_t3_thread_url(text: str, start: int) -> int:
    """Consume a bare ``t3-thread://...`` URL, keeping trailing punctuation."""
    n = len(text)
    i = start + len("t3-thread://")
    while i < n and text[i] not in " \t\n<>)\"'\\]":
        i += 1
    while i > start + len("t3-thread://") and text[i - 1] in ".,;:!?":
        i -= 1
    return i


def _render_inline(text: str) -> str:
    """Render inline Markdown to Telegram-safe HTML in a single recursive pass."""
    parts: list[str] = []
    n = len(text)
    i = 0
    stripped_bare_url = False

    while i < n:
        ch = text[i]

        # Backslash escape for Markdown punctuation only.
        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE_MD_CHARS:
            parts.append(html.escape(text[i + 1], quote=False))
            i += 2
            continue

        # Inline code span (no Markdown parsing inside).
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            close = _find_inline_code_end(text, j, tick_len)
            if close != -1:
                code = text[j:close]
                if len(code) >= 2 and code[0] == " " and code[-1] == " " and code.strip():
                    code = code[1:-1]
                parts.append(f"<code>{html.escape(code, quote=False)}</code>")
                i = close + tick_len
                continue
            parts.append("`" * tick_len)
            i = j
            continue

        # Bare t3-thread:// URL outside markdown link syntax.
        if (
            (ch == "t" or ch == "T")
            and text[i : i + 12].lower() == "t3-thread://"
        ):
            end = _consume_bare_t3_thread_url(text, i)
            stripped_bare_url = True
            i = end
            continue

        # Markdown link: [label](url).
        if ch == "[":
            label_end = _parse_link_label(text, i)
            if (
                label_end != -1
                and label_end + 1 < n
                and text[label_end + 1] == "("
            ):
                dest = _parse_link_dest(text, label_end + 1)
                if dest is not None:
                    raw_label = text[i + 1 : label_end]
                    raw_url, close_paren = dest
                    url = raw_url.strip()
                    lowered = url.lower()
                    if (
                        lowered.startswith(_SAFE_URL_SCHEMES)
                        and not any(c.isspace() for c in url)
                    ):
                        rendered_label = (
                            _render_inline(raw_label)
                            if raw_label.strip()
                            else html.escape(url, quote=False)
                        )
                        if rendered_label:
                            safe_href = html.escape(url, quote=True)
                            parts.append(
                                f'<a href="{safe_href}">{rendered_label}</a>'
                            )
                    else:
                        # Internal schemes (t3-thread://, file://, etc.) never
                        # become href links; keep only a clean bold label.
                        rendered_label = _render_inline(raw_label).strip()
                        if rendered_label:
                            parts.append(_wrap_tag("b", rendered_label))
                    i = close_paren + 1
                    continue

        # Emphasis delimiters: ***, **, __, *, _.
        if ch == "*":
            j = i
            while j < n and text[j] == "*":
                j += 1
            run = j - i
            if run >= 3 and j < n and not text[j].isspace():
                close = _find_emphasis_end(text, j, "***")
                if close != -1:
                    inner = _render_inline(text[j:close])
                    parts.append(_wrap_tag("b", _wrap_tag("i", inner)))
                    i = close + 3
                    continue
            if run == 2 and j < n and not text[j].isspace():
                close = _find_emphasis_end(text, j, "**")
                if close != -1:
                    inner = _render_inline(text[j:close])
                    parts.append(_wrap_tag("b", inner))
                    i = close + 2
                    continue
            if run == 1 and j < n and not text[j].isspace():
                close = _find_emphasis_end(text, j, "*")
                if close != -1:
                    inner = _render_inline(text[j:close])
                    parts.append(_wrap_tag("i", inner))
                    i = close + 1
                    continue
            parts.append("*" * run)
            i = j
            continue

        if ch == "_":
            prev_ch = text[i - 1] if i > 0 else ""
            j = i
            while j < n and text[j] == "_":
                j += 1
            run = j - i
            if not _is_word_char(prev_ch) and j < n and not text[j].isspace():
                if run == 2:
                    close = _find_emphasis_end(
                        text, j, "__", word_bounded=True
                    )
                    if close != -1:
                        inner = _render_inline(text[j:close])
                        parts.append(_wrap_tag("b", inner))
                        i = close + 2
                        continue
                if run == 1:
                    close = _find_emphasis_end(
                        text, j, "_", word_bounded=True
                    )
                    if close != -1:
                        inner = _render_inline(text[j:close])
                        parts.append(_wrap_tag("i", inner))
                        i = close + 1
                        continue
            parts.append("_" * run)
            i = j
            continue

        parts.append(html.escape(ch, quote=False))
        i += 1

    rendered = "".join(parts)
    if stripped_bare_url:
        # Clean up empty parens and doubled horizontal spaces left by removal.
        rendered = re.sub(r"\([ \t]*\)", "", rendered)
        rendered = _MULTI_SPACE_RE.sub(" ", rendered)
        rendered = re.sub(r"[ \t]+([.,;:!?])", r"\1", rendered)
        rendered = rendered.strip()
    return rendered


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown text to clean, escaped Telegram HTML.

    Uses ``<b>``, ``<i>``, ``<code>``, ``<pre><code>``, ``<a>`` (http/https
    only), and ``<blockquote>``.  Custom schemes such as ``t3-thread://`` and
    ``file://`` are converted to bold labels (or stripped if bare).
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return ""

    lines = normalized.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    def ensure_blank_line() -> None:
        if out and out[-1] != "":
            out.append("")

    while i < n:
        line = lines[i]

        # Fenced code block (``` or ~~~).
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            fence_indent, fence_marker, fence_info = fence_match.groups()
            fence_char = fence_marker[0]
            fence_len = len(fence_marker)
            # Single-line inline code such as ```code``` is not a code fence.
            if fence_char != "`" or "`" not in fence_info:
                close_re = re.compile(
                    rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
                )
                code_lines: list[str] = []
                indent_strip = len(fence_indent)
                i += 1
                while i < n and not close_re.match(lines[i]):
                    code_line = lines[i]
                    if indent_strip and code_line.startswith(fence_indent):
                        code_line = code_line[indent_strip:]
                    code_lines.append(code_line)
                    i += 1
                if i < n:
                    i += 1
                code_body = "\n".join(code_lines)
                if code_body:
                    escaped_code = html.escape(code_body, quote=False)
                    out.append(f"<pre><code>{escaped_code}</code></pre>")
                continue

        # Blank line (collapse runs to at most one blank line).
        if not line.strip():
            ensure_blank_line()
            i += 1
            continue

        # Heading -> bold section title with blank-line separation above.
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            raw_heading = _TRAILING_HEADING_HASH_RE.sub(
                "", heading_match.group(2).strip()
            ).strip()
            rendered_heading = _render_inline(raw_heading)
            if rendered_heading:
                ensure_blank_line()
                out.append(_wrap_tag("b", rendered_heading))
            i += 1
            continue

        # Blockquote -> <blockquote>...</blockquote>.
        bq_match = _BLOCKQUOTE_RE.match(line)
        if bq_match:
            quote_lines: list[str] = []
            while i < n:
                m = _BLOCKQUOTE_RE.match(lines[i])
                if not m:
                    break
                rendered_q = _render_inline(m.group(1))
                quote_lines.append(rendered_q)
                i += 1
            quote_body = "\n".join(q for q in quote_lines if q != "")
            if quote_body:
                out.append(f"<blockquote>{quote_body}</blockquote>")
            continue

        # Bullet list item -> tidy "• " item preserving nesting.
        bullet_match = _BULLET_RE.match(line)
        if bullet_match:
            raw_indent, _, item_text = bullet_match.groups()
            spaces = min(6, (len(raw_indent.expandtabs(4)) // 2) * 2)
            rendered_item = _render_inline(item_text)
            if rendered_item:
                out.append(f"{' ' * spaces}• {rendered_item}")
            i += 1
            continue

        # Regular line.
        rendered_line = _render_inline(line)
        if rendered_line:
            out.append(rendered_line)
        elif line.strip():
            # Line contained only a stripped bare t3-thread:// URL.
            pass
        i += 1

    while out and out[0] == "":
        out.pop(0)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def html_to_plain_text(html_text: str) -> str:
    """Strip Telegram HTML tags and decode entities for HTTP 400 fallback."""
    without_tags = _HTML_TAG_STRIP_RE.sub("", html_text or "")
    return html.unescape(without_tags)


def _tokenize_html(html_text: str) -> list[tuple[str, str]]:
    """Tokenize HTML into atomic ``open``, ``close``, ``entity``, or ``text``."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    for match in _HTML_TOKEN_RE.finditer(html_text):
        start, end = match.span()
        if start > pos:
            for ch in html_text[pos:start]:
                tokens.append(("text", ch))
        raw = match.group(0)
        if raw.startswith("</"):
            tag_match = _HTML_TAG_NAME_RE.match(raw)
            name = tag_match.group(1).lower() if tag_match else ""
            tokens.append(("close", f"{name}|{raw}"))
        elif raw.startswith("<"):
            tag_match = _HTML_TAG_NAME_RE.match(raw)
            name = tag_match.group(1).lower() if tag_match else ""
            tokens.append(("open", f"{name}|{raw}"))
        else:
            tokens.append(("entity", raw))
        pos = end
    if pos < len(html_text):
        for ch in html_text[pos:]:
            tokens.append(("text", ch))
    return tokens


def _closing_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(f"</{name}>" for name, _ in reversed(stack))


def _reopen_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(raw for _, raw in stack)


def _apply_stack_token(
    stack: list[tuple[str, str]], kind: str, value: str
) -> list[tuple[str, str]]:
    if kind == "open":
        name, raw = value.split("|", 1)
        next_stack = list(stack)
        next_stack.append((name, raw))
        return next_stack
    if kind == "close":
        name, _ = value.split("|", 1)
        next_stack = list(stack)
        for idx in range(len(next_stack) - 1, -1, -1):
            if next_stack[idx][0] == name:
                del next_stack[idx]
                break
        return next_stack
    return stack


def _token_raw(kind: str, value: str) -> str:
    if kind in ("open", "close"):
        return value.split("|", 1)[1]
    return value


def _split_telegram_html_tokens(
    tokens: list[tuple[str, str]], limit: int
) -> list[str]:
    chunks: list[str] = []
    n = len(tokens)
    pos = 0
    open_stack: list[tuple[str, str]] = []
    min_preferred = max(1, min(256, limit // 4))

    while pos < n:
        # Skip leading blank newlines at top level between chunks.
        if not open_stack:
            while (
                pos < n
                and tokens[pos][0] == "text"
                and tokens[pos][1] == "\n"
            ):
                pos += 1
            if pos >= n:
                break

        prefix = _reopen_tags(open_stack)
        prefix_u16 = utf16_len(prefix)
        stack = list(open_stack)
        cur_u16 = prefix_u16
        has_content = False
        body_parts: list[str] = []

        # Track best split boundary per priority tier (1 = best, 10 = hard cut).
        # Each entry is (end_body_len, next_pos, stack_snapshot, cur_u16_at_cut).
        candidates: dict[int, tuple[int, int, list[tuple[str, str]], int]] = {}
        prev_text_ch = ""
        last_non_ws_ch = ""

        idx = pos
        while idx < n:
            kind, value = tokens[idx]
            raw = _token_raw(kind, value)
            tok_u16 = utf16_len(raw)
            next_stack = _apply_stack_token(stack, kind, value)
            close_u16 = utf16_len(_closing_tags(next_stack))
            if cur_u16 + tok_u16 + close_u16 > limit:
                break

            body_parts.append(raw)
            cur_u16 += tok_u16
            stack = next_stack
            if kind in ("text", "entity"):
                has_content = True

            if has_content:
                at_top = not stack
                next_pos = idx + 1
                stack_copy = list(stack)
                body_len = len(body_parts)
                next_kind = tokens[next_pos][0] if next_pos < n else ""

                if kind == "text":
                    if value == "\n" and prev_text_ch == "\n":
                        candidates[1 if at_top else 6] = (
                            body_len,
                            next_pos,
                            stack_copy,
                            cur_u16,
                        )
                    elif value == "\n":
                        candidates[2 if at_top else 7] = (
                            body_len,
                            next_pos,
                            stack_copy,
                            cur_u16,
                        )
                    elif value == " " and last_non_ws_ch in ".!?":
                        candidates[3 if at_top else 8] = (
                            body_len,
                            next_pos,
                            stack_copy,
                            cur_u16,
                        )
                    elif value == " ":
                        candidates[4 if at_top else 9] = (
                            body_len,
                            next_pos,
                            stack_copy,
                            cur_u16,
                        )
                if at_top and next_kind == "open":
                    candidates[5] = (body_len, next_pos, stack_copy, cur_u16)
                candidates[10] = (body_len, next_pos, stack_copy, cur_u16)

            if kind == "text":
                prev_text_ch = value
                if not value.isspace():
                    last_non_ws_ch = value
            elif kind == "entity":
                prev_text_ch = ""
                last_non_ws_ch = value[-1]
            idx += 1

        if idx >= n:
            body = "".join(body_parts)
            chunk = prefix + body + _closing_tags(stack)
            if body.strip():
                chunks.append(chunk)
            break

        if not candidates:
            # Extremely tight limit: emit a single atomic token with wrappers.
            kind, value = tokens[pos]
            raw = _token_raw(kind, value)
            next_stack = _apply_stack_token(open_stack, kind, value)
            chunk = prefix + raw + _closing_tags(next_stack)
            chunks.append(chunk)
            open_stack = next_stack
            pos += 1
            continue

        chosen: tuple[int, int, list[tuple[str, str]], int] | None = None
        for tier in range(1, 11):
            cand = candidates.get(tier)
            if cand is not None and cand[3] >= min_preferred:
                chosen = cand
                break
        if chosen is None:
            for tier in range(1, 11):
                cand = candidates.get(tier)
                if cand is not None:
                    chosen = cand
                    break

        assert chosen is not None
        body_len, next_pos, cut_stack, _ = chosen
        body = "".join(body_parts[:body_len])
        if not cut_stack:
            body = body.rstrip("\n")
        elif body.endswith("\n"):
            # Avoid adding a spurious trailing blank line inside reopened <pre>.
            body = body[:-1]
        chunk = prefix + body + _closing_tags(cut_stack)
        if body.strip():
            chunks.append(chunk)
        open_stack = cut_stack
        pos = next_pos

    return chunks


def split_telegram_html(
    html_text: str, limit: int = TELEGRAM_HTML_MAX_CHARS
) -> list[str]:
    """Split Telegram HTML into balanced chunks within ``limit`` UTF-16 units.

    Never splits inside an HTML tag or entity, prefers paragraph/line/sentence
    boundaries outside open tags, and closes/reopens any tag (such as
    ``<pre><code>...</code></pre>``) that must span chunks.
    """
    if limit < 32:
        raise ValueError("limit must be at least 32 UTF-16 code units")
    if not html_text or not html_text.strip():
        return []
    if utf16_len(html_text) <= limit:
        return [html_text]
    return _split_telegram_html_tokens(_tokenize_html(html_text), limit)


def _is_html_parse_error(error: TelegramError) -> bool:
    """Return True only for Telegram HTTP 400 HTML entity parse errors."""
    if error.code != 400:
        return False
    desc = (error.description or "").lower()
    return any(marker in desc for marker in _HTML_PARSE_ERROR_MARKERS)


def _is_message_not_modified(error: TelegramError) -> bool:
    if error.code != 400:
        return False
    return "message is not modified" in (error.description or "").lower()


def _is_edit_target_missing(error: TelegramError) -> bool:
    if error.code != 400:
        return False
    desc = (error.description or "").lower()
    return any(
        marker in desc
        for marker in (
            "message to edit not found",
            "message can't be edited",
            "message cannot be edited",
            "message_id_invalid",
            "message not found",
        )
    )


def _is_delete_target_benign(error: TelegramError) -> bool:
    if error.code != 400:
        return False
    desc = (error.description or "").lower()
    return any(
        marker in desc
        for marker in (
            "message to delete not found",
            "message not found",
            "message_id_invalid",
            "message can't be deleted",
            "message cannot be deleted",
        )
    )


def _is_unpin_target_benign(error: TelegramError) -> bool:
    if error.code != 400:
        return False
    desc = (error.description or "").lower()
    return any(
        marker in desc
        for marker in (
            "message is not pinned",
            "message to unpin not found",
            "message not found",
            "message_id_invalid",
            "message can't be unpinned",
            "message cannot be unpinned",
        )
    )


class TelegramClient:
    def __init__(
        self,
        token: str,
        api_base: str = DEFAULT_TELEGRAM_API_BASE,
        *,
        owner_id: str = "",
        timeout: float = TELEGRAM_HTTP_TIMEOUT,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE,
        max_backoff: float = MAX_BACKOFF,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.owner_id = str(owner_id)
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self._sleep = sleep_fn

    def _call(
        self,
        method: str,
        payload: dict[str, Any],
        timeout: float | None = None,
        *,
        status_out: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                http_status = int(
                    getattr(response, "status", None)
                    or response.getcode()
                    or 200
                )
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            raw_error = ""
            try:
                raw_error = error.read(4096).decode("utf-8", "replace")
            except Exception:
                pass
            body: dict[str, Any] = {}
            try:
                parsed = json.loads(raw_error)
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                pass
            code = body.get("error_code") or error.code
            description = str(
                body.get("description")
                or raw_error.strip()
                or error.reason
                or ""
            )[:300]
            retry_after = (body.get("parameters") or {}).get("retry_after")
            raise TelegramError(
                method,
                code=_as_int(code) if code is not None else None,
                description=description,
                retry_after=(
                    _as_float(retry_after, 0.0)
                    if retry_after is not None
                    else None
                ),
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise TelegramError(
                method, code=None, description=type(error).__name__
            ) from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise TelegramError(
                method, code=None, description="invalid JSON response"
            ) from None
        if not isinstance(body, dict) or not body.get("ok"):
            description = (
                str(body.get("description") or "")[:300]
                if isinstance(body, dict)
                else ""
            )
            parameters = (
                body.get("parameters") if isinstance(body, dict) else None
            ) or {}
            raise TelegramError(
                method,
                code=(
                    _as_int(body.get("error_code"))
                    if isinstance(body, dict)
                    and body.get("error_code") is not None
                    else None
                ),
                description=description,
                retry_after=(
                    _as_float(parameters.get("retry_after"), 0.0)
                    if parameters.get("retry_after") is not None
                    else None
                ),
            )
        if status_out is not None:
            status_out["http_status"] = http_status
            status_out["ok"] = bool(body.get("ok"))
        return body.get("result")

    def _sleep_before_retry(
        self, attempt: int, error: TelegramError
    ) -> None:
        if error.retry_after is not None:
            delay = min(max(0.0, float(error.retry_after)), 30.0)
        else:
            delay = min(
                self.backoff_base * (2**attempt), self.max_backoff
            )
        if delay > 0:
            self._sleep(delay)

    def get_me(self) -> dict[str, Any]:
        result = self._call("getMe", {})
        return result if isinstance(result, dict) else {}

    def get_webhook_info(self) -> dict[str, Any]:
        result = self._call("getWebhookInfo", {})
        return result if isinstance(result, dict) else {}

    def get_file(self, file_id: str) -> dict[str, Any]:
        attempts = 0
        while True:
            try:
                result = self._call("getFile", {"file_id": file_id})
                return result if isinstance(result, dict) else {}
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    def download_file(
        self,
        file_path: str,
        *,
        max_bytes: int = TELEGRAM_MAX_FILE_BYTES,
        timeout: float | None = None,
    ) -> bytes:
        safe_path = _sanitize_telegram_file_path(file_path)
        url = f"{self.api_base}/file/bot{self.token}/{safe_path}"
        attempts = 0
        while True:
            request = urllib.request.Request(url, method="GET")
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout or self.timeout
                ) as response:
                    content_length = response.headers.get("Content-Length")
                    if content_length is not None:
                        try:
                            declared = int(content_length.strip())
                        except ValueError:
                            declared = None
                        if declared is not None and declared > max_bytes:
                            raise MediaRejectedError(
                                "too_large",
                                "That file is too large. Telegram bots can "
                                "only download files up to 20 MiB.",
                            )
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        remaining = max_bytes - total
                        to_read = min(DOWNLOAD_CHUNK_BYTES, remaining + 1)
                        chunk = response.read(to_read)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise MediaRejectedError(
                                "too_large",
                                "That file is too large. Telegram bots can "
                                "only download files up to 20 MiB.",
                            )
                        chunks.append(chunk)
                    if total == 0:
                        raise MediaRejectedError(
                            "empty",
                            "That file appears to be empty, so I couldn't "
                            "forward it.",
                        )
                    return b"".join(chunks)
            except MediaRejectedError:
                raise
            except urllib.error.HTTPError as error:
                retry_after = None
                raw_retry = error.headers.get("Retry-After") if error.headers else None
                if raw_retry is not None:
                    try:
                        retry_after = float(raw_retry.strip())
                    except ValueError:
                        retry_after = None
                tg_error = TelegramError(
                    "downloadFile",
                    code=_as_int(error.code) if error.code is not None else None,
                    description=f"HTTP {error.code}",
                    retry_after=retry_after,
                )
                if tg_error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, tg_error)
                    attempts += 1
                    continue
                raise tg_error from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                tg_error = TelegramError(
                    "downloadFile",
                    code=None,
                    description=type(error).__name__,
                )
                if tg_error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, tg_error)
                    attempts += 1
                    continue
                raise tg_error from None

    def get_updates(
        self,
        *,
        offset: int,
        timeout: int = TELEGRAM_LONG_POLL_TIMEOUT,
        allowed_updates: tuple[str, ...] = ("message", "callback_query"),
    ) -> list[dict[str, Any]]:
        result = self._call(
            "getUpdates",
            {
                "offset": int(offset),
                "timeout": int(timeout),
                "allowed_updates": list(allowed_updates),
            },
            timeout=max(self.timeout, timeout + 10),
        )
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    def send_message(
        self,
        text: str,
        *,
        chat_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        reply_markup_last: bool = False,
    ) -> list[int]:
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        rendered_html = markdown_to_telegram_html(text or "")
        if not rendered_html:
            return []
        message_ids: list[int] = []
        chunks = split_telegram_html(
            rendered_html, TELEGRAM_HTML_MAX_CHARS
        )
        last_index = len(chunks) - 1
        for index, chunk_html in enumerate(chunks):
            if reply_markup_last:
                chunk_markup = (
                    reply_markup if index == last_index else None
                )
            else:
                chunk_markup = reply_markup if index == 0 else None
            result = self._send_chunk(
                chat,
                chunk_html,
                reply_markup=chunk_markup,
            )
            if isinstance(result, dict) and isinstance(
                result.get("message_id"), int
            ):
                message_ids.append(result["message_id"])
        return message_ids

    def send_html_message(
        self,
        html_text: str,
        *,
        chat_id: str | None = None,
        disable_notification: bool = False,
        disable_web_page_preview: bool = True,
        reply_markup: dict[str, Any] | None = None,
        status_out: dict[str, Any] | None = None,
    ) -> list[int]:
        """Send already-rendered Telegram HTML without Markdown conversion."""
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        if not html_text or not html_text.strip():
            return []
        message_ids: list[int] = []
        for index, chunk_html in enumerate(
            split_telegram_html(html_text, TELEGRAM_HTML_MAX_CHARS)
        ):
            result = self._send_chunk(
                chat,
                chunk_html,
                disable_notification=disable_notification,
                disable_web_page_preview=disable_web_page_preview,
                reply_markup=reply_markup if index == 0 else None,
                status_out=status_out,
            )
            if isinstance(result, dict) and isinstance(
                result.get("message_id"), int
            ) and not isinstance(result.get("message_id"), bool):
                message_ids.append(result["message_id"])
        return message_ids

    send_html = send_html_message

    def edit_message(
        self,
        message_id: int,
        html_text: str,
        *,
        chat_id: str | None = None,
        disable_web_page_preview: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Edit an existing Telegram message with HTML (plain fallback)."""
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise ValueError("message_id must be an integer")
        if not html_text or not html_text.strip():
            raise ValueError("html_text is required")
        plain = False
        attempts = 0
        while True:
            payload: dict[str, Any] = {
                "chat_id": chat,
                "message_id": message_id,
                "text": html_to_plain_text(html_text) if plain else html_text,
                "disable_web_page_preview": bool(disable_web_page_preview),
            }
            if not plain:
                payload["parse_mode"] = "HTML"
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            try:
                result = self._call("editMessageText", payload)
                if isinstance(result, dict):
                    return result
                return {"message_id": message_id}
            except TelegramError as error:
                if not plain and _is_html_parse_error(error):
                    plain = True
                    log_event(
                        "telegram_html_fallback",
                        method="editMessageText",
                        status_code=400,
                        char_count=len(html_text),
                    )
                    continue
                if _is_message_not_modified(error):
                    return {
                        "message_id": message_id,
                        "not_modified": True,
                    }
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    edit_message_text = edit_message

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        *,
        show_alert: bool = False,
    ) -> bool:
        """Acknowledge an inline-keyboard callback query quickly."""
        query_id = str(callback_query_id or "").strip()
        if not query_id:
            raise ValueError("callback_query_id is required")
        payload: dict[str, Any] = {"callback_query_id": query_id}
        if text is not None:
            payload["text"] = str(text)[:200]
        if show_alert:
            payload["show_alert"] = True
        attempts = 0
        while True:
            try:
                result = self._call("answerCallbackQuery", payload)
                if isinstance(result, bool):
                    return result
                return True
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    answer_callback = answer_callback_query

    def delete_message(
        self,
        message_id: int,
        *,
        chat_id: str | None = None,
    ) -> bool:
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise ValueError("message_id must be an integer")
        attempts = 0
        while True:
            try:
                result = self._call(
                    "deleteMessage",
                    {"chat_id": chat, "message_id": message_id},
                )
                if isinstance(result, bool):
                    return result
                return True
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    def pin_message(
        self,
        message_id: int,
        *,
        chat_id: str | None = None,
        disable_notification: bool = True,
    ) -> bool:
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise ValueError("message_id must be an integer")
        attempts = 0
        while True:
            try:
                result = self._call(
                    "pinChatMessage",
                    {
                        "chat_id": chat,
                        "message_id": message_id,
                        "disable_notification": bool(disable_notification),
                    },
                )
                if isinstance(result, bool):
                    return result
                return True
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    pin_chat_message = pin_message

    def unpin_chat_message(
        self,
        message_id: int,
        *,
        chat_id: str | None = None,
    ) -> bool:
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            raise ValueError("message_id must be an integer")
        attempts = 0
        while True:
            try:
                result = self._call(
                    "unpinChatMessage",
                    {"chat_id": chat, "message_id": message_id},
                )
                if isinstance(result, bool):
                    return result
                return True
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    unpin_message = unpin_chat_message

    def set_my_commands(
        self, commands: list[dict[str, str]] | tuple[dict[str, str], ...]
    ) -> bool:
        normalized: list[dict[str, str]] = []
        for entry in commands:
            if not isinstance(entry, dict):
                raise ValueError("commands must be dict entries")
            command = str(entry.get("command") or "").strip()
            description = str(entry.get("description") or "").strip()
            if not command or not description:
                raise ValueError(
                    "command and description are required for each command"
                )
            normalized.append(
                {"command": command, "description": description}
            )
        if not normalized:
            raise ValueError("commands must not be empty")
        payload: dict[str, Any] = {"commands": normalized}
        attempts = 0
        while True:
            try:
                result = self._call("setMyCommands", payload)
                if isinstance(result, bool):
                    return result
                return True
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    def get_my_commands(self) -> list[dict[str, Any]]:
        attempts = 0
        while True:
            try:
                result = self._call("getMyCommands", {})
                if not isinstance(result, list):
                    return []
                return [
                    dict(entry)
                    for entry in result
                    if isinstance(entry, dict)
                ]
            except TelegramError as error:
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise

    def _send_chunk(
        self,
        chat: str,
        html_text: str,
        *,
        disable_notification: bool = False,
        disable_web_page_preview: bool = True,
        reply_markup: dict[str, Any] | None = None,
        status_out: dict[str, Any] | None = None,
    ) -> Any:
        plain = False
        attempts = 0
        while True:
            payload: dict[str, Any] = {
                "chat_id": chat,
                "text": html_to_plain_text(html_text) if plain else html_text,
                "disable_web_page_preview": bool(disable_web_page_preview),
            }
            if not plain:
                payload["parse_mode"] = "HTML"
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            if disable_notification:
                payload["disable_notification"] = True
            try:
                if status_out is None:
                    return self._call("sendMessage", payload)
                return self._call(
                    "sendMessage", payload, status_out=status_out
                )
            except TelegramError as error:
                if not plain and _is_html_parse_error(error):
                    plain = True
                    log_event(
                        "telegram_html_fallback",
                        status_code=400,
                        char_count=len(html_text),
                    )
                    continue
                if error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, error)
                    attempts += 1
                    continue
                raise


def _extract_mcp_text(result: dict[str, Any]) -> str | None:
    content = result.get("content")
    if not isinstance(content, list):
        return None
    parts = [
        str(item.get("text"))
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    ]
    return "\n".join(parts) if parts else None


class MCPClient:
    """Minimal MCP streamable-HTTP JSON-RPC client for T3 thread tools."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout: float = MCP_TIMEOUT,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE,
        max_backoff: float = MAX_BACKOFF,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self._sleep = sleep_fn
        self._lock = threading.RLock()
        self._session_id: str | None = None
        self._initialized = False
        self._request_id = 0
        self.protocol_version = "2025-03-26"

    def _post(
        self, payload: dict[str, Any], *, timeout: float | None = None
    ) -> Any:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + self.token,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                session_id = response.headers.get(
                    "Mcp-Session-Id"
                ) or response.headers.get("mcp-session-id")
                if session_id:
                    self._session_id = session_id
                content_type = response.headers.get("content-type", "")
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            raw_error = ""
            try:
                raw_error = error.read(4096).decode("utf-8", "replace")
            except Exception:
                pass
            message = ""
            try:
                body = json.loads(raw_error)
                if isinstance(body, dict):
                    message = str(
                        body.get("message")
                        or body.get("error")
                        or raw_error
                    )
                else:
                    message = raw_error
            except ValueError:
                message = raw_error
            status = error.code
            lowered = message.lower()
            raise MCPError(
                status=status,
                message=message.strip() or f"HTTP {status}",
                transient=status == 429 or status >= 500,
                session_invalid=(
                    status == 404 or "session" in lowered
                ),
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise MCPError(
                status=None,
                message=type(error).__name__,
                transient=True,
            ) from None
        text = raw.strip()
        if not text:
            return None
        if "text/event-stream" in content_type:
            messages: list[Any] = []
            for line in text.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                try:
                    messages.append(json.loads(data))
                except ValueError:
                    continue
            if not messages:
                return None
            wanted_id = payload.get("id")
            if wanted_id is not None:
                for message in reversed(messages):
                    if (
                        isinstance(message, dict)
                        and message.get("id") == wanted_id
                    ):
                        return message
            return messages[-1]
        try:
            return json.loads(text)
        except ValueError:
            raise MCPError(
                status=None,
                message="invalid JSON response",
                transient=True,
            ) from None

    def _initialize_locked(self) -> None:
        self._session_id = None
        self._initialized = False
        self._request_id += 1
        response = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {},
                    "clientInfo": {
                        "name": "telegram-t3-chat-bridge",
                        "version": "1.0",
                    },
                },
            }
        )
        if not isinstance(response, dict) or "result" not in response:
            raise MCPError(
                status=None,
                message="initialize returned no result",
                transient=True,
            )
        result = response.get("result") or {}
        protocol = (
            result.get("protocolVersion")
            if isinstance(result, dict)
            else None
        )
        if isinstance(protocol, str) and protocol:
            self.protocol_version = protocol
        self._post(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
        )
        self._initialized = True

    def _sleep_before_retry(self, attempt: int, error: MCPError) -> None:
        delay = min(self.backoff_base * (2**attempt), self.max_backoff)
        if delay > 0:
            self._sleep(delay)

    def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            attempts = 0
            reset_attempted = False
            while True:
                try:
                    if not self._initialized:
                        self._initialize_locked()
                    self._request_id += 1
                    response = self._post(
                        {
                            "jsonrpc": "2.0",
                            "id": self._request_id,
                            "method": "tools/call",
                            "params": {
                                "name": name,
                                "arguments": arguments,
                            },
                        }
                    )
                    if not isinstance(response, dict):
                        raise MCPError(
                            status=None,
                            message="empty MCP response",
                            transient=True,
                        )
                    if "error" in response:
                        error = response.get("error") or {}
                        message = (
                            str(error.get("message") or error)
                            if isinstance(error, dict)
                            else str(error)
                        )
                        code = (
                            error.get("code")
                            if isinstance(error, dict)
                            else None
                        )
                        raise MCPError(
                            status=None,
                            message=message,
                            transient=code in {-32603},
                        )
                    result = response.get("result")
                    if not isinstance(result, dict):
                        raise MCPError(
                            status=None,
                            message="tool call returned no result",
                            transient=True,
                        )
                    if result.get("isError"):
                        raise MCPToolError(
                            name, _extract_mcp_text(result) or ""
                        )
                    structured = result.get("structuredContent")
                    if isinstance(structured, dict):
                        return structured
                    text = _extract_mcp_text(result)
                    if text is not None:
                        try:
                            parsed = json.loads(text)
                        except ValueError:
                            return {"text": text}
                        if isinstance(parsed, dict):
                            return parsed
                        return {"value": parsed}
                    return result
                except MCPError as error:
                    if (
                        error.session_invalid
                        and not reset_attempted
                        and not isinstance(error, MCPToolError)
                    ):
                        self._session_id = None
                        self._initialized = False
                        reset_attempted = True
                        continue
                    if (
                        error.transient
                        and not isinstance(error, MCPToolError)
                        and attempts < self.max_attempts - 1
                    ):
                        self._sleep_before_retry(attempts, error)
                        attempts += 1
                        continue
                    raise

    def prepare_attachment_upload(
        self,
        *,
        attachment_type: str,
        name: str,
        mime_type: str,
        size_bytes: int,
    ) -> dict[str, Any]:
        return self.call_tool(
            "t3_attachment_prepare_upload",
            {
                "upload": {
                    "type": attachment_type,
                    "name": name,
                    "mimeType": mime_type,
                    "sizeBytes": int(size_bytes),
                }
            },
        )

    def upload_attachment_bytes(
        self,
        prepared: dict[str, Any],
        data: bytes,
        *,
        mime_type: str,
        timeout: float = UPLOAD_TIMEOUT,
    ) -> None:
        upload_url = resolve_upload_url(self.url, prepared)
        headers = {
            "Content-Type": mime_type,
            "Content-Length": str(len(data)),
        }
        attempts = 0
        while True:
            request = urllib.request.Request(
                upload_url,
                data=data,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout
                ) as response:
                    status = getattr(response, "status", None)
                    if status is None:
                        status = response.getcode()
                    if status is not None and not (200 <= int(status) < 300):
                        raise MCPError(
                            status=int(status),
                            message=f"upload returned HTTP {status}",
                            transient=int(status) == 429 or int(status) >= 500,
                        )
                    return
            except urllib.error.HTTPError as error:
                raw_error = ""
                try:
                    raw_error = error.read(1024).decode("utf-8", "replace")
                except Exception:
                    pass
                status = int(error.code)
                mcp_error = MCPError(
                    status=status,
                    message=(raw_error.strip() or f"HTTP {status}")[:300],
                    transient=status == 429 or status >= 500,
                )
                if mcp_error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, mcp_error)
                    attempts += 1
                    continue
                raise mcp_error from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                mcp_error = MCPError(
                    status=None,
                    message=type(error).__name__,
                    transient=True,
                )
                if mcp_error.transient and attempts < self.max_attempts - 1:
                    self._sleep_before_retry(attempts, mcp_error)
                    attempts += 1
                    continue
                raise mcp_error from None

    def send_thread_attachments(
        self,
        *,
        thread_id: str,
        message: str,
        attachments: list[dict[str, Any]],
        client_request_id: str,
    ) -> dict[str, Any]:
        return self.call_tool(
            "t3_thread_send_attachments",
            {
                "threadId": thread_id,
                "clientRequestId": client_request_id,
                "message": message,
                "attachments": attachments,
            },
        )


def is_non_human_user_message_text(text: Any) -> bool:
    """Return True if user_message text matches a known T3 agent/automated prefix."""
    if not isinstance(text, str):
        return False
    stripped = text.lstrip()
    if not stripped:
        return False
    if stripped.startswith(NON_HUMAN_USER_MESSAGE_PREFIXES):
        return True
    return bool(_DELEGATED_TASK_QUESTION_RE.match(stripped))


def is_human_t3_user_message(item: dict[str, Any]) -> bool:
    """Return True if a ``t3_thread_read`` ``user_message`` came from T3 UI.

    Callers must also check ``StateStore.is_bridge_originated(item)`` to ignore
    echoes of messages forwarded by this bridge.
    """
    if item.get("type") != "user_message":
        return False
    if item.get("subagentId") is not None:
        return False
    if item.get("visibility") not in (None, "local"):
        return False
    created_by = item.get("createdBy")
    if created_by is not None and created_by != "user":
        return False
    if item.get("creationSource") in NON_HUMAN_CREATION_SOURCES:
        return False
    sender_thread_id = item.get("senderThreadId")
    if isinstance(sender_thread_id, str) and sender_thread_id:
        return False
    if is_non_human_user_message_text(item.get("text")):
        return False
    return True


class Bridge:
    def __init__(
        self,
        config: BridgeConfig,
        state: StateStore,
        telegram: TelegramClient,
        mcp: MCPClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[..., None] = log_event,
    ):
        self.config = config
        self.state = state
        self.telegram = telegram
        self.mcp = mcp
        self._clock = clock
        self._now = time_fn
        self._sleep = sleep_fn
        self._log = log_fn
        self._dashboard_lock = threading.RLock()
        self._attention_path = (
            Path(config.attention_file)
            if config.attention_file is not None
            else state.path.parent / attention.STATE_FILE
        )
        self._owner_card_outbox_path = (
            self._attention_path.parent / OWNER_CARD_OUTBOX_FILE
        )
        self._last_tracker_error: str | None = None
        self._last_tracker_summary: tuple[int, int, int, int] | None = None
        self._last_credit_error: str | None = None
        dashboard_state = state.dashboard_state()
        self._health_lock = threading.Lock()
        self._health: dict[str, Any] = {
            "status": "starting",
            "active_channel": state.active_channel(),
            "outbound_seeded": (
                state.outbound_cursor(config.thread_id) is not None
            ),
            "outbound_cursor": state.outbound_cursor(config.thread_id),
            "telegram_offset": state.telegram_offset(),
            "dashboard_enabled": bool(config.dashboard_enabled),
            "dashboard_message_id": dashboard_state.get("message_id"),
        }
        configure_redaction(config.telegram_token, config.mcp_token)

    # -- health ---------------------------------------------------------

    def write_health(self, **updates: Any) -> None:
        with self._health_lock:
            self._health.update(updates)
            self._health["updated_at"] = (
                datetime.now(timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
                + "Z"
            )
            snapshot = dict(self._health)
        path = self.config.health_file
        if path is None:
            return
        try:
            atomic_write_json(path, snapshot)
        except OSError as error:
            self._log(
                "health_write_error", error=type(error).__name__
            )

    def read_health(self) -> dict[str, Any]:
        with self._health_lock:
            return dict(self._health)

    def _record_sent_ids(
        self, message_ids: Any, *, sent_at: float | None = None
    ) -> None:
        self.state.record_sent_messages(
            message_ids,
            sent_at=self._now() if sent_at is None else sent_at,
        )

    def _record_exchange_ids(
        self,
        message_ids: Any,
        *,
        direction: str,
        sent_at: float | None = None,
    ) -> None:
        self.state.record_exchange_messages(
            message_ids,
            direction=direction,
            sent_at=self._now() if sent_at is None else sent_at,
        )

    def _record_incoming_exchange(self, message: dict[str, Any]) -> None:
        message_id = message.get("message_id")
        if (
            isinstance(message_id, int)
            and not isinstance(message_id, bool)
            and message_id > 0
        ):
            self._record_exchange_ids([message_id], direction="in")

    def process_owner_card_outbox(self) -> int:
        """Send queued one-off owner cards and track them for /clear."""
        path = self._owner_card_outbox_path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as error:
            self._log(
                "owner_card_outbox_error",
                error=type(error).__name__,
            )
            return 0
        cards = raw.get("cards") if isinstance(raw, dict) else raw
        if not isinstance(cards, list):
            return 0
        changed = False
        sent_count = 0
        now_epoch = self._now()
        for entry in cards:
            if not isinstance(entry, dict):
                changed = True
                continue
            status = entry.get("status")
            if status in {"sent", "failed", "error"}:
                continue
            html_text = str(entry.get("html") or "").strip()
            key = (
                str(entry.get("key") or entry.get("id") or "").strip()[:120]
                or "owner-card"
            )
            if not html_text:
                entry["status"] = "failed"
                entry["last_error"] = "empty html"
                changed = True
                continue
            reply_markup = entry.get("reply_markup")
            if not isinstance(reply_markup, dict):
                reply_markup = None
            status_meta: dict[str, Any] = {}
            try:
                message_ids = self.telegram.send_html_message(
                    html_text,
                    chat_id=self.config.owner_id,
                    disable_notification=bool(
                        entry.get("disable_notification", False)
                    ),
                    disable_web_page_preview=bool(
                        entry.get("disable_web_page_preview", True)
                    ),
                    reply_markup=reply_markup,
                    status_out=status_meta,
                )
            except TelegramError as error:
                entry["status"] = "failed"
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                entry["last_error"] = (
                    error.description or type(error).__name__
                )[:160]
                entry["last_status_code"] = error.code
                changed = True
                self._log(
                    "owner_card_error",
                    card_key=key,
                    status_code=error.code,
                    error=entry["last_error"],
                    attempt=entry["attempts"],
                )
                continue
            if not message_ids:
                entry["status"] = "failed"
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                entry["last_error"] = "sendMessage returned no message_id"
                entry["last_status_code"] = status_meta.get("http_status")
                changed = True
                self._log(
                    "owner_card_error",
                    card_key=key,
                    status_code=status_meta.get("http_status"),
                    error=entry["last_error"],
                    attempt=entry["attempts"],
                )
                continue
            self._record_sent_ids(message_ids, sent_at=now_epoch)
            entry.update(
                {
                    "status": "sent",
                    "message_id": message_ids[0],
                    "message_ids": message_ids,
                    "sent_at": now_epoch,
                    "http_status": status_meta.get("http_status"),
                    "ok": status_meta.get("ok"),
                }
            )
            entry.pop("last_error", None)
            changed = True
            sent_count += 1
            self._log(
                "owner_card_sent",
                card_key=key,
                http_status=status_meta.get("http_status"),
                ok=status_meta.get("ok"),
                status_code=status_meta.get("http_status"),
                message_id=message_ids[0],
                message_count=len(message_ids),
            )
        if changed:
            try:
                atomic_write_json(path, {"version": 1, "cards": cards})
            except OSError as error:
                self._log(
                    "owner_card_outbox_write_error",
                    error=type(error).__name__,
                )
        return sent_count

    # -- live attention dashboard ---------------------------------------

    def _sync_tracker_if_configured(
        self, *, now: Any = None, timeout: float | None = None
    ) -> None:
        if not self.config.tracker_url:
            return
        effective_timeout = self.config.tracker_timeout
        if timeout is not None:
            effective_timeout = max(
                1.0, min(float(timeout), self.config.tracker_timeout)
            )
        try:
            stats = attention.sync_tracker_attention(
                self.config.tracker_url,
                public_url=self.config.tracker_public_url,
                state_file=self._attention_path,
                now=now,
                timeout=effective_timeout,
            )
        except Exception as error:
            message = f"{type(error).__name__}: {str(error)[:160]}"
            if message != self._last_tracker_error:
                self._last_tracker_error = message
                self._log("tracker_sync_error", error=message)
            return
        self._last_tracker_error = None
        summary = (
            _as_int(stats.get("added"), 0),
            _as_int(stats.get("updated"), 0),
            _as_int(stats.get("removed"), 0),
            _as_int(stats.get("active_total"), 0),
        )
        if summary != self._last_tracker_summary:
            self._last_tracker_summary = summary
            self._log(
                "tracker_synced",
                added=summary[0],
                updated=summary[1],
                removed=summary[2],
                active_total=summary[3],
            )

    def _credit_burn_lines(self, *, now: Any = None) -> list[str]:
        try:
            lines = gcp_credits.credit_burn_lines_for_state_dir(
                self._attention_path.parent, now=now
            )
        except Exception as error:
            message = f"{type(error).__name__}: {str(error)[:160]}"
            if message != self._last_credit_error:
                self._last_credit_error = message
                self._log("credit_burn_error", error=message)
            return []
        self._last_credit_error = None
        return lines

    def _create_dashboard_locked(
        self,
        html_text: str,
        content_hash: str,
        items: list[dict[str, Any]],
        *,
        event: str = "dashboard_created",
        old_message_id: int | None = None,
    ) -> str:
        message_ids = self.telegram.send_html_message(
            html_text,
            chat_id=self.config.owner_id,
            disable_notification=True,
        )
        if not message_ids:
            raise TelegramError(
                "sendMessage",
                code=None,
                description="dashboard send returned no message_id",
            )
        message_id = message_ids[0]
        self._record_sent_ids(message_ids)
        self.state.set_dashboard_message(message_id, content_hash)
        pinned = False
        if self.config.dashboard_pin:
            try:
                self.telegram.pin_message(
                    message_id,
                    chat_id=self.config.owner_id,
                    disable_notification=True,
                )
                pinned = True
            except Exception as error:
                self._log(
                    "dashboard_pin_error",
                    message_id=message_id,
                    status_code=getattr(error, "code", None),
                    error=type(error).__name__,
                )
        fields: dict[str, Any] = {
            "message_id": message_id,
            "item_count": len(items),
            "pinned": pinned,
        }
        if old_message_id is not None:
            fields["old_message_id"] = old_message_id
        self._log(event, **fields)
        return "created" if event == "dashboard_created" else "recreated"

    def _send_pending_alerts_locked(
        self,
        items: list[dict[str, Any]],
        *,
        now: Any = None,
    ) -> int:
        pending = attention.pending_alert_items(
            items,
            state_file=self._attention_path,
            now=now,
        )
        sent = 0
        for item in pending:
            item_id = item.get("id")
            fingerprint = attention.item_fingerprint(item)
            html_text = attention.render_alert_html(item)
            try:
                message_ids = self.telegram.send_html_message(
                    html_text,
                    chat_id=self.config.owner_id,
                    disable_notification=False,
                )
            except TelegramError as error:
                if error.permanent:
                    if isinstance(item_id, str) and item_id:
                        attention.mark_alerted(
                            item_id,
                            fingerprint,
                            state_file=self._attention_path,
                            now=now,
                        )
                    self._log(
                        "attention_alert_error",
                        item_id=item_id,
                        severity=item.get("severity"),
                        status_code=error.code,
                        permanent=True,
                    )
                    continue
                self._log(
                    "attention_alert_retry",
                    item_id=item_id,
                    severity=item.get("severity"),
                    status_code=error.code,
                )
                raise
            if message_ids:
                self._record_sent_ids(message_ids)
            if isinstance(item_id, str) and item_id:
                attention.mark_alerted(
                    item_id,
                    fingerprint,
                    state_file=self._attention_path,
                    now=now,
                )
            sent += 1
            self._log(
                "attention_alert_sent",
                item_id=item_id,
                category=attention.normalize_category(item.get("category")),
                severity=item.get("severity"),
                message_ids=message_ids,
                url_present=bool(item.get("url")),
            )
        return sent

    def _send_card_message_locked(
        self, card: dict[str, Any], *, sent_at: float
    ) -> int:
        message_ids = self.telegram.send_html_message(
            card["html"],
            chat_id=self.config.owner_id,
            disable_notification=True,
            reply_markup=card.get("reply_markup"),
        )
        if not message_ids:
            raise TelegramError(
                "sendMessage",
                code=None,
                description="dashboard card send returned no message_id",
            )
        self._record_sent_ids(message_ids, sent_at=sent_at)
        return message_ids[0]

    def _pin_status_card_locked(self, message_id: int) -> bool:
        if not self.config.dashboard_pin:
            return False
        try:
            self.telegram.pin_message(
                message_id,
                chat_id=self.config.owner_id,
                disable_notification=True,
            )
            return True
        except Exception as error:
            self._log(
                "dashboard_pin_error",
                message_id=message_id,
                status_code=getattr(error, "code", None),
                error=type(error).__name__,
            )
            return False

    def _filter_dismissed_items_locked(
        self, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Hide dismissed items while their condition is unchanged.

        A dismissal lives only while its underlying active item is present
        with the same content fingerprint.  Once the producer removes the
        item (recovery) or recreates a fresh incident, the dismissal is
        pruned so a later identical sign-out/re-expire appears again.
        """
        dismissals = self.state.dismissals()
        if not dismissals:
            return list(items)
        by_id = {
            str(item.get("id") or ""): item
            for item in items
            if isinstance(item, dict) and item.get("id")
        }
        for item_id, entry in list(dismissals.items()):
            item = by_id.get(item_id)
            if item is None:
                self.state.remove_dismissal(item_id)
                dismissals.pop(item_id, None)
                continue
            stored_created = entry.get("item_created_at")
            current_created = item.get("created_at")
            if (
                stored_created
                and current_created
                and stored_created != current_created
            ):
                self.state.remove_dismissal(item_id)
                dismissals.pop(item_id, None)
                continue
            if attention.dismissal_fingerprint(item) != entry.get(
                "fingerprint"
            ):
                self.state.remove_dismissal(item_id)
                dismissals.pop(item_id, None)
        visible: list[dict[str, Any]] = []
        for item in items:
            item_id = str(item.get("id") or "")
            entry = dismissals.get(item_id)
            if (
                entry is not None
                and entry.get("fingerprint")
                == attention.dismissal_fingerprint(item)
            ):
                continue
            visible.append(item)
        return visible

    def _render_status_cards_locked(
        self,
        *,
        sync_tracker: bool = False,
        now: Any = None,
        timeout: float | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if sync_tracker:
            self._sync_tracker_if_configured(now=now, timeout=timeout)
        try:
            raw_items = attention.active_items(
                state_file=self._attention_path, now=now
            )
        except Exception as error:
            self._log(
                "attention_read_error", error=type(error).__name__
            )
            raw_items = []
        visible_items = self._filter_dismissed_items_locked(raw_items)
        credit_lines = self._credit_burn_lines(now=now)
        cards = attention.render_dashboard_cards(
            visible_items,
            now=now,
            tracker_public_url=self._tracker_public_url(),
            credit_lines=credit_lines,
        )
        return visible_items, cards

    def _send_status_batch_locked(
        self,
        *,
        sync_tracker: bool = False,
        timeout: float | None = None,
        now: Any = None,
        sent_at: float | None = None,
    ) -> tuple[int, list[int]]:
        visible_items, cards = self._render_status_cards_locked(
            sync_tracker=sync_tracker, now=now, timeout=timeout
        )
        now_epoch = self._now() if sent_at is None else float(sent_at)
        message_ids: list[int] = []
        for card in cards:
            if (
                card["kind"] == "item"
                and card.get("token")
                and card.get("item_id")
            ):
                self.state.remember_callback_token(
                    card["token"], card["item_id"]
                )
            try:
                message_id = self._send_card_message_locked(
                    card, sent_at=now_epoch
                )
            except Exception as error:
                self._log(
                    "status_card_send_error",
                    card_key=card.get("key"),
                    kind=card.get("kind"),
                    status_code=getattr(error, "code", None),
                    error=(
                        getattr(error, "description", "")
                        or type(error).__name__
                    )[:160],
                )
                continue
            self.state.set_card_message(
                card["key"],
                message_id=message_id,
                content_hash=card["content_hash"],
                sent_at=now_epoch,
                kind=card["kind"],
                item_id=card.get("item_id"),
                token=card.get("token"),
                track_dashboard=False,
            )
            message_ids.append(message_id)
        cards_now = self.state.card_messages()
        self.write_health(
            dashboard_enabled=False,
            dashboard_message_id=None,
            dashboard_card_count=len(cards_now),
            dashboard_item_count=len(visible_items),
            dashboard_ok=True,
        )
        return len(visible_items), message_ids

    def _sync_status_cards_locked(
        self,
        *,
        sync_tracker: bool = False,
        force: bool = False,
        now: Any = None,
        timeout: float | None = None,
    ) -> str:
        visible_items, cards = self._render_status_cards_locked(
            sync_tracker=sync_tracker, now=now, timeout=timeout
        )
        desired = {card["key"]: card for card in cards}
        existing_cards = self.state.card_messages()
        had_cards = bool(existing_cards)
        now_epoch = self._now()
        created = 0
        edited = 0
        recreated = 0
        deleted = 0
        for card in cards:
            if (
                card["kind"] == "item"
                and card.get("token")
                and card.get("item_id")
            ):
                self.state.remember_callback_token(
                    card["token"], card["item_id"]
                )
        for card in cards:
            key = card["key"]
            running = existing_cards.get(key)
            reply_markup = card.get("reply_markup")
            if running is not None:
                content_changed = (
                    running.get("content_hash") != card["content_hash"]
                )
                force_status = bool(
                    force
                    and card["kind"] == attention.CARD_STATUS_KEY
                )
                if not (content_changed or force_status):
                    if card["kind"] == "item" and (
                        running.get("item_id") != card["item_id"]
                        or running.get("token") != card["token"]
                    ):
                        self.state.set_card_message(
                            key,
                            message_id=running["message_id"],
                            content_hash=running["content_hash"],
                            sent_at=running["sent_at"],
                            kind=card["kind"],
                            item_id=card.get("item_id"),
                            token=card.get("token"),
                            track_dashboard=False,
                        )
                    continue
                try:
                    self.telegram.edit_message(
                        running["message_id"],
                        card["html"],
                        chat_id=self.config.owner_id,
                        reply_markup=reply_markup,
                    )
                except TelegramError as error:
                    if _is_message_not_modified(error):
                        self.state.set_card_message(
                            key,
                            message_id=running["message_id"],
                            content_hash=card["content_hash"],
                            sent_at=running["sent_at"],
                            kind=card["kind"],
                            item_id=card.get("item_id"),
                            token=card.get("token"),
                            track_dashboard=False,
                        )
                        continue
                    if error.permanent and _is_edit_target_missing(error):
                        old_message_id = running["message_id"]
                        try:
                            self.telegram.delete_message(
                                old_message_id,
                                chat_id=self.config.owner_id,
                            )
                        except TelegramError as delete_error:
                            if not _is_delete_target_benign(delete_error):
                                self._log(
                                    "status_card_recreate_delete_error",
                                    card_key=key,
                                    message_id=old_message_id,
                                    status_code=delete_error.code,
                                    error=(
                                        delete_error.description or ""
                                    )[:160],
                                )
                        try:
                            new_message_id = (
                                self._send_card_message_locked(
                                    card, sent_at=now_epoch
                                )
                            )
                        except TelegramError as send_error:
                            self._log(
                                "status_card_send_error",
                                card_key=key,
                                kind=card["kind"],
                                status_code=send_error.code,
                                error=(
                                    send_error.description
                                    or type(send_error).__name__
                                )[:160],
                            )
                            continue
                        self.state.remove_sent_messages([old_message_id])
                        self.state.set_card_message(
                            key,
                            message_id=new_message_id,
                            content_hash=card["content_hash"],
                            sent_at=now_epoch,
                            kind=card["kind"],
                            item_id=card.get("item_id"),
                            token=card.get("token"),
                            track_dashboard=False,
                        )
                        recreated += 1
                        self._log(
                            "status_card_recreated",
                            card_key=key,
                            message_id=new_message_id,
                            old_message_id=old_message_id,
                        )
                        continue
                    self._log(
                        "status_card_edit_error",
                        card_key=key,
                        message_id=running["message_id"],
                        status_code=error.code,
                        error=(
                            error.description or type(error).__name__
                        )[:160],
                    )
                    continue
                else:
                    self.state.set_card_message(
                        key,
                        message_id=running["message_id"],
                        content_hash=card["content_hash"],
                        sent_at=running["sent_at"],
                        kind=card["kind"],
                        item_id=card.get("item_id"),
                        token=card.get("token"),
                        track_dashboard=False,
                    )
                    edited += 1
                    self._log(
                        "status_card_edited",
                        card_key=key,
                        kind=card["kind"],
                        message_id=running["message_id"],
                        item_count=(
                            len(visible_items)
                            if card["kind"] == attention.CARD_STATUS_KEY
                            else None
                        ),
                    )
            else:
                try:
                    message_id = self._send_card_message_locked(
                        card, sent_at=now_epoch
                    )
                except TelegramError as error:
                    self._log(
                        "status_card_send_error",
                        card_key=key,
                        kind=card["kind"],
                        status_code=error.code,
                        error=(
                            error.description or type(error).__name__
                        )[:160],
                    )
                    continue
                self.state.set_card_message(
                    key,
                    message_id=message_id,
                    content_hash=card["content_hash"],
                    sent_at=now_epoch,
                    kind=card["kind"],
                    item_id=card.get("item_id"),
                    token=card.get("token"),
                    track_dashboard=False,
                )
                created += 1
                self._log(
                    "status_card_created",
                    card_key=key,
                    kind=card["kind"],
                    message_id=message_id,
                    item_id=card.get("item_id"),
                    item_count=(
                        len(visible_items)
                        if card["kind"] == attention.CARD_STATUS_KEY
                        else None
                    ),
                )
        for key, entry in list(existing_cards.items()):
            if key in desired:
                continue
            message_id = entry.get("message_id")
            if (
                not isinstance(message_id, int)
                or isinstance(message_id, bool)
                or message_id <= 0
            ):
                self.state.remove_card_message(key)
                continue
            outcome = "deleted"
            status_code: int | None = None
            error_desc: str | None = None
            try:
                self.telegram.delete_message(
                    message_id, chat_id=self.config.owner_id
                )
            except TelegramError as error:
                status_code = error.code
                error_desc = (error.description or "")[:160]
                if _is_delete_target_benign(error):
                    outcome = "pruned"
                elif error.permanent:
                    outcome = "pruned_permanent"
                else:
                    self._log(
                        "status_card_delete_error",
                        card_key=key,
                        message_id=message_id,
                        status_code=status_code,
                        error=error_desc,
                        transient=True,
                    )
                    continue
            self.state.remove_card_message(key)
            self.state.remove_sent_messages([message_id])
            deleted += 1
            self._log(
                "status_card_deleted",
                card_key=key,
                kind=entry.get("kind"),
                message_id=message_id,
                outcome=outcome,
                status_code=status_code,
                error=error_desc,
            )
        if recreated:
            action = "recreated"
        elif created and not had_cards:
            action = "created"
        elif created or edited or deleted:
            action = "edited"
        else:
            action = "unchanged"
        cards_now = self.state.card_messages()
        self.write_health(
            dashboard_enabled=False,
            dashboard_message_id=None,
            dashboard_card_count=len(cards_now),
            dashboard_item_count=len(visible_items),
            dashboard_ok=True,
        )
        return action

    def _delete_status_command_message_locked(
        self, message: dict[str, Any], *, now_epoch: float
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "deleted": False,
            "skipped_old": False,
            "missing": False,
            "failed": False,
            "status_code": None,
            "error": None,
        }
        command_id = message.get("message_id")
        if (
            not isinstance(command_id, int)
            or isinstance(command_id, bool)
            or command_id <= 0
        ):
            return result
        raw_date = message.get("date")
        if isinstance(raw_date, (int, float)) and not isinstance(
            raw_date, bool
        ):
            age = now_epoch - float(raw_date)
            if age > CLEAR_DELETE_WINDOW_SECONDS:
                result["skipped_old"] = True
                return result
        try:
            self.telegram.delete_message(
                command_id, chat_id=self.config.owner_id
            )
            result["deleted"] = True
        except TelegramError as error:
            result["status_code"] = error.code
            result["error"] = (error.description or "")[:160]
            if _is_delete_target_benign(error):
                result["missing"] = True
            else:
                result["failed"] = True
        except Exception as error:
            result["failed"] = True
            result["error"] = type(error).__name__
        return result

    def retire_dashboard_on_startup(self) -> str:
        """Retire the legacy pinned dashboard and delete old cards once."""
        with self._dashboard_lock:
            cards = self.state.card_messages()
            dashboard = self.state.dashboard_state()
            legacy_id = dashboard.get("message_id")
            candidates: dict[int, str] = {}
            if (
                isinstance(legacy_id, int)
                and not isinstance(legacy_id, bool)
                and legacy_id > 0
            ):
                candidates[legacy_id] = "legacy_dashboard"
            for entry in cards.values():
                message_id = entry.get("message_id")
                if (
                    isinstance(message_id, int)
                    and not isinstance(message_id, bool)
                    and message_id > 0
                ):
                    candidates.setdefault(
                        message_id, str(entry.get("kind") or "card")
                    )
            if not candidates:
                self.state.clear_card_messages()
                self.state.clear_dashboard()
                self.write_health(
                    dashboard_enabled=False,
                    dashboard_message_id=None,
                    dashboard_card_count=0,
                )
                return "noop"
            outcomes: list[dict[str, Any]] = []
            removed_sent_ids: list[int] = []
            for message_id, kind in candidates.items():
                unpin_outcome = "unpinned"
                unpin_code: int | None = None
                unpin_error: str | None = None
                try:
                    self.telegram.unpin_chat_message(
                        message_id, chat_id=self.config.owner_id
                    )
                except TelegramError as error:
                    unpin_code = error.code
                    unpin_error = (
                        error.description or type(error).__name__
                    )[:160]
                    if _is_unpin_target_benign(error):
                        unpin_outcome = "already_unpinned"
                    else:
                        unpin_outcome = "error"
                except Exception as error:
                    unpin_error = type(error).__name__
                    unpin_outcome = "error"
                delete_outcome = "deleted"
                delete_code: int | None = None
                delete_error: str | None = None
                try:
                    self.telegram.delete_message(
                        message_id, chat_id=self.config.owner_id
                    )
                except TelegramError as error:
                    delete_code = error.code
                    delete_error = (
                        error.description or type(error).__name__
                    )[:160]
                    if _is_delete_target_benign(error):
                        delete_outcome = "already_deleted"
                    elif error.permanent:
                        delete_outcome = "permanent_error"
                    else:
                        delete_outcome = "error"
                except Exception as error:
                    delete_error = type(error).__name__
                    delete_outcome = "error"
                if delete_outcome in {
                    "deleted",
                    "already_deleted",
                    "permanent_error",
                }:
                    removed_sent_ids.append(message_id)
                outcome = {
                    "message_id": message_id,
                    "kind": kind,
                    "unpin_outcome": unpin_outcome,
                    "delete_outcome": delete_outcome,
                }
                if unpin_code is not None:
                    outcome["unpin_status_code"] = unpin_code
                if unpin_error:
                    outcome["unpin_error"] = unpin_error
                if delete_code is not None:
                    outcome["delete_status_code"] = delete_code
                if delete_error:
                    outcome["delete_error"] = delete_error
                outcomes.append(outcome)
                self._log(
                    "dashboard_card_retired",
                    message_id=message_id,
                    kind=kind,
                    unpin_outcome=unpin_outcome,
                    delete_outcome=delete_outcome,
                    unpin_status_code=unpin_code,
                    delete_status_code=delete_code,
                    unpin_error=unpin_error,
                    delete_error=delete_error,
                )
            self.state.clear_card_messages()
            self.state.clear_dashboard()
            if removed_sent_ids:
                self.state.remove_sent_messages(removed_sent_ids)
            suppressed_alerts = 0
            try:
                active = attention.active_items(
                    state_file=self._attention_path
                )
            except Exception as error:
                active = []
                self._log(
                    "dashboard_retire_attention_error",
                    error=type(error).__name__,
                )
            for item in active:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    continue
                fingerprint = attention.item_fingerprint(item)
                if item.get("alerted_fingerprint") == fingerprint:
                    continue
                try:
                    if attention.mark_alerted(
                        item_id,
                        fingerprint,
                        state_file=self._attention_path,
                    ):
                        suppressed_alerts += 1
                except Exception as error:
                    self._log(
                        "dashboard_retire_alert_error",
                        item_id=item_id,
                        error=type(error).__name__,
                    )
            self.write_health(
                dashboard_enabled=False,
                dashboard_message_id=None,
                dashboard_card_count=0,
                dashboard_item_count=0,
                dashboard_ok=True,
            )
            self._log(
                "dashboard_retired",
                message_ids=[
                    entry["message_id"] for entry in outcomes
                ],
                card_count=len(cards),
                outcomes=outcomes,
                alerts_suppressed=suppressed_alerts,
            )
            return "retired"

    def sync_attention_alerts(
        self,
        *,
        now: Any = None,
        sync_tracker: bool = True,
        timeout: float | None = None,
    ) -> str:
        """Send genuine new urgent attention items as normal messages."""
        if self.config.dashboard_enabled:
            return "disabled"
        if not self.config.dashboard_alerts:
            return "disabled"
        with self._dashboard_lock:
            if sync_tracker:
                self._sync_tracker_if_configured(now=now, timeout=timeout)
            try:
                raw_items = attention.active_items(
                    state_file=self._attention_path, now=now
                )
            except Exception as error:
                self._log(
                    "attention_read_error", error=type(error).__name__
                )
                return "error"
            visible_items = self._filter_dismissed_items_locked(raw_items)
            sent = self._send_pending_alerts_locked(
                visible_items, now=now
            )
            return "alerted" if sent else "unchanged"

    def sync_dashboard(
        self,
        *,
        force: bool = False,
        now: Any = None,
        sync_tracker: bool = True,
        notice: Any = None,
        send_alerts: bool = True,
    ) -> str:
        """Reconcile the per-card attention dashboard and pending alerts."""
        if not self.config.dashboard_enabled:
            return "disabled"
        with self._dashboard_lock:
            if sync_tracker:
                self._sync_tracker_if_configured(now=now)
            raw_items = attention.active_items(
                state_file=self._attention_path, now=now
            )
            visible_items = self._filter_dismissed_items_locked(raw_items)
            credit_lines = self._credit_burn_lines(now=now)
            tracker_public_url = self._tracker_public_url()
            cards = attention.render_dashboard_cards(
                visible_items,
                now=now,
                tracker_public_url=tracker_public_url,
                credit_lines=credit_lines,
                notice=notice,
            )
            desired = {card["key"]: card for card in cards}
            existing_cards = self.state.card_messages()
            dashboard = self.state.dashboard_state()
            legacy_id = dashboard.get("message_id")
            legacy_migrated = False
            if (
                isinstance(legacy_id, int)
                and not isinstance(legacy_id, bool)
                and legacy_id > 0
                and attention.CARD_STATUS_KEY not in existing_cards
            ):
                outcome = "deleted"
                error_code: int | None = None
                error_desc: str | None = None
                try:
                    self.telegram.delete_message(
                        legacy_id, chat_id=self.config.owner_id
                    )
                except TelegramError as error:
                    error_code = error.code
                    error_desc = (error.description or "")[:160]
                    if _is_delete_target_benign(error):
                        outcome = "deleted"
                    elif error.permanent:
                        outcome = "pruned_permanent"
                    else:
                        self._log(
                            "dashboard_migration_retry",
                            old_message_id=legacy_id,
                            status_code=error_code,
                            error=error_desc,
                        )
                        raise
                self.state.clear_dashboard()
                self.state.remove_sent_messages([legacy_id])
                legacy_migrated = True
                suppressed_alerts = 0
                for item in visible_items:
                    item_id = item.get("id")
                    if isinstance(item_id, str) and item_id:
                        attention.mark_alerted(
                            item_id,
                            attention.item_fingerprint(item),
                            state_file=self._attention_path,
                            now=now,
                        )
                        suppressed_alerts += 1
                self._log(
                    "dashboard_migrated",
                    old_message_id=legacy_id,
                    delete_outcome=outcome,
                    status_code=error_code,
                    error=error_desc,
                    card_count=len(cards),
                    item_count=len(visible_items),
                    alerts_suppressed=suppressed_alerts,
                )
            had_cards = bool(existing_cards)
            created = 0
            edited = 0
            recreated = 0
            deleted = 0
            now_epoch = self._now()
            for card in cards:
                if card["kind"] == "item":
                    self.state.remember_callback_token(
                        card["token"], card["item_id"]
                    )
            for card in cards:
                key = card["key"]
                running = existing_cards.get(key)
                reply_markup = card.get("reply_markup")
                if running is not None:
                    content_changed = (
                        running.get("content_hash")
                        != card["content_hash"]
                    )
                    force_status = bool(
                        force
                        and card["kind"] == attention.CARD_STATUS_KEY
                    )
                    notice_status = bool(
                        notice
                        and card["kind"] == attention.CARD_STATUS_KEY
                    )
                    if not (
                        content_changed or force_status or notice_status
                    ):
                        if card["kind"] == "item" and (
                            running.get("item_id") != card["item_id"]
                            or running.get("token") != card["token"]
                        ):
                            self.state.set_card_message(
                                key,
                                message_id=running["message_id"],
                                content_hash=running["content_hash"],
                                sent_at=running["sent_at"],
                                kind=card["kind"],
                                item_id=card.get("item_id"),
                                token=card.get("token"),
                            )
                        continue
                    try:
                        self.telegram.edit_message(
                            running["message_id"],
                            card["html"],
                            chat_id=self.config.owner_id,
                            reply_markup=reply_markup,
                        )
                    except TelegramError as error:
                        if _is_message_not_modified(error):
                            self.state.set_card_message(
                                key,
                                message_id=running["message_id"],
                                content_hash=card["content_hash"],
                                sent_at=running["sent_at"],
                                kind=card["kind"],
                                item_id=card.get("item_id"),
                                token=card.get("token"),
                            )
                            continue
                        if error.permanent and _is_edit_target_missing(error):
                            old_message_id = running["message_id"]
                            try:
                                self.telegram.delete_message(
                                    old_message_id,
                                    chat_id=self.config.owner_id,
                                )
                            except TelegramError as delete_error:
                                if not _is_delete_target_benign(
                                    delete_error
                                ):
                                    self._log(
                                        "dashboard_recreate_delete_error",
                                        card_key=key,
                                        message_id=old_message_id,
                                        status_code=delete_error.code,
                                        error=(
                                            delete_error.description or ""
                                        )[:160],
                                    )
                            new_message_id = (
                                self._send_card_message_locked(
                                    card, sent_at=now_epoch
                                )
                            )
                            self.state.remove_sent_messages(
                                [old_message_id]
                            )
                            self.state.set_card_message(
                                key,
                                message_id=new_message_id,
                                content_hash=card["content_hash"],
                                sent_at=now_epoch,
                                kind=card["kind"],
                                item_id=card.get("item_id"),
                                token=card.get("token"),
                            )
                            if card["kind"] == attention.CARD_STATUS_KEY:
                                self._pin_status_card_locked(
                                    new_message_id
                                )
                            recreated += 1
                            self._log(
                                "dashboard_recreated",
                                card_key=key,
                                message_id=new_message_id,
                                old_message_id=old_message_id,
                                item_count=(
                                    len(visible_items)
                                    if card["kind"]
                                    == attention.CARD_STATUS_KEY
                                    else None
                                ),
                            )
                            continue
                        raise
                    else:
                        self.state.set_card_message(
                            key,
                            message_id=running["message_id"],
                            content_hash=card["content_hash"],
                            sent_at=running["sent_at"],
                            kind=card["kind"],
                            item_id=card.get("item_id"),
                            token=card.get("token"),
                        )
                        edited += 1
                        self._log(
                            "dashboard_edited",
                            card_key=key,
                            kind=card["kind"],
                            message_id=running["message_id"],
                            item_count=(
                                len(visible_items)
                                if card["kind"]
                                == attention.CARD_STATUS_KEY
                                else None
                            ),
                        )
                else:
                    message_id = self._send_card_message_locked(
                        card, sent_at=now_epoch
                    )
                    self.state.set_card_message(
                        key,
                        message_id=message_id,
                        content_hash=card["content_hash"],
                        sent_at=now_epoch,
                        kind=card["kind"],
                        item_id=card.get("item_id"),
                        token=card.get("token"),
                    )
                    created += 1
                    if card["kind"] == attention.CARD_STATUS_KEY:
                        pinned = self._pin_status_card_locked(message_id)
                        self._log(
                            "dashboard_created",
                            card_key=key,
                            message_id=message_id,
                            item_count=len(visible_items),
                            card_count=len(cards),
                            pinned=pinned,
                        )
                    else:
                        self._log(
                            "dashboard_card_created",
                            card_key=key,
                            kind=card["kind"],
                            message_id=message_id,
                            item_id=card.get("item_id"),
                        )
            for key, entry in list(existing_cards.items()):
                if key in desired:
                    continue
                message_id = entry.get("message_id")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    self.state.remove_card_message(key)
                    continue
                outcome = "deleted"
                status_code: int | None = None
                error_desc = None
                try:
                    self.telegram.delete_message(
                        message_id, chat_id=self.config.owner_id
                    )
                except TelegramError as error:
                    status_code = error.code
                    error_desc = (error.description or "")[:160]
                    if _is_delete_target_benign(error):
                        outcome = "pruned"
                    elif error.permanent:
                        outcome = "pruned_permanent"
                    else:
                        self._log(
                            "dashboard_card_delete_error",
                            card_key=key,
                            message_id=message_id,
                            status_code=status_code,
                            error=error_desc,
                            transient=True,
                        )
                        raise
                self.state.remove_card_message(key)
                self.state.remove_sent_messages([message_id])
                deleted += 1
                self._log(
                    "dashboard_card_deleted",
                    card_key=key,
                    kind=entry.get("kind"),
                    message_id=message_id,
                    outcome=outcome,
                    status_code=status_code,
                    error=error_desc,
                )
            alerts_sent = 0
            if (
                not legacy_migrated
                and send_alerts
                and self.config.dashboard_alerts
            ):
                alerts_sent = self._send_pending_alerts_locked(
                    visible_items, now=now
                )
            if recreated:
                action = "recreated"
            elif created and not had_cards:
                action = "created"
            elif created or edited or deleted:
                action = "edited"
            elif alerts_sent:
                action = "alerted"
            else:
                action = "unchanged"
            cards_now = self.state.card_messages()
            status_card = cards_now.get(attention.CARD_STATUS_KEY)
            self.write_health(
                dashboard_ok=True,
                dashboard_message_id=(
                    status_card.get("message_id")
                    if status_card is not None
                    else self.state.dashboard_state().get("message_id")
                ),
                dashboard_card_count=len(cards_now),
                dashboard_item_count=len(visible_items),
            )
            return action

    def _tracker_public_url(self) -> str:
        configured = self.config.tracker_public_url
        if (
            not configured
            or configured.rstrip("/")
            == attention.DEFAULT_TRACKER_PUBLIC_URL.rstrip("/")
        ):
            return attention.resolve_tracker_public_url(None)
        return attention.resolve_tracker_public_url(configured)

    def _build_clear_notice(
        self,
        *,
        deleted: int,
        skipped: int,
        missing: int,
        failed: int,
        nothing_tracked: bool,
    ) -> str:
        if nothing_tracked:
            if self.config.dashboard_enabled:
                return "Nothing tracked to clear — dashboard refreshed."
            return "Nothing tracked to clear."
        noun = "message" if deleted == 1 else "messages"
        parts = [f"Cleared {deleted} {noun}"]
        if skipped:
            parts.append(
                f"skipped {skipped} older than 48h "
                "(Telegram's 48h delete limit)"
            )
        if missing:
            parts.append(f"{missing} already deleted or not found")
        if failed:
            parts.append(f"{failed} could not be deleted")
        text = "; ".join(parts)
        if self.config.dashboard_enabled:
            return text + " — dashboard refreshed."
        return text + "."

    def _send_clear_notice(self, notice: str) -> None:
        if not notice:
            return
        try:
            message_ids = self.telegram.send_html_message(
                f"<i>{html.escape(notice, quote=False)}</i>",
                chat_id=self.config.owner_id,
                disable_notification=True,
            )
        except Exception as error:
            self._log(
                "clear_notice_error",
                status_code=getattr(error, "code", None),
                error=type(error).__name__,
            )
            return
        if message_ids:
            self._record_sent_ids(message_ids)
            self._record_exchange_ids(message_ids, direction="out")

    def _delete_for_clear(
        self, message_ids: list[int]
    ) -> list[tuple[int, str, TelegramError | None]]:
        def attempt(message_id: int):
            try:
                self.telegram.delete_message(
                    message_id, chat_id=self.config.owner_id
                )
            except TelegramError as error:
                if _is_delete_target_benign(error):
                    return (message_id, "missing", error)
                return (message_id, "failed", error)
            return (message_id, "deleted", None)

        if len(message_ids) <= 8:
            return [attempt(message_id) for message_id in message_ids]
        with ThreadPoolExecutor(
            max_workers=min(8, len(message_ids))
        ) as pool:
            return list(pool.map(attempt, message_ids))

    def _handle_clear(
        self, update_id: int, message: dict[str, Any]
    ) -> str:
        """Delete recent tracked bot messages locally and reset the dashboard."""
        started = self._clock()
        with self._dashboard_lock:
            now_epoch = self._now()
            tracked = self.state.sent_messages()
            card_messages = self.state.card_messages()
            exchange_messages = self.state.exchange_messages()
            settled_messages = self.state.settled_messages()
            dashboard = self.state.dashboard_state()
            legacy_id = dashboard.get("message_id")
            has_legacy_dashboard_id = (
                isinstance(legacy_id, int)
                and not isinstance(legacy_id, bool)
                and legacy_id > 0
            )
            tracked_ids: set[int] = set()
            candidates: dict[int, float | None] = {}
            for entry in tracked:
                message_id = entry.get("message_id")
                if not isinstance(message_id, int) or isinstance(
                    message_id, bool
                ):
                    continue
                if message_id <= 0:
                    continue
                tracked_ids.add(message_id)
                raw_sent_at = entry.get("sent_at")
                sent_at = (
                    float(raw_sent_at)
                    if isinstance(raw_sent_at, (int, float))
                    and not isinstance(raw_sent_at, bool)
                    else None
                )
                candidates.setdefault(message_id, sent_at)
            for entry in card_messages.values():
                message_id = entry.get("message_id")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                tracked_ids.add(message_id)
                raw_sent_at = entry.get("sent_at")
                sent_at = (
                    float(raw_sent_at)
                    if isinstance(raw_sent_at, (int, float))
                    and not isinstance(raw_sent_at, bool)
                    else None
                )
                candidates.setdefault(message_id, sent_at)
            for entry in exchange_messages:
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                tracked_ids.add(message_id)
                raw_sent_at = entry.get("sent_at")
                sent_at = (
                    float(raw_sent_at)
                    if isinstance(raw_sent_at, (int, float))
                    and not isinstance(raw_sent_at, bool)
                    else None
                )
                candidates.setdefault(message_id, sent_at)
            for entry in settled_messages:
                if not isinstance(entry, dict):
                    continue
                message_id = entry.get("message_id")
                if (
                    not isinstance(message_id, int)
                    or isinstance(message_id, bool)
                    or message_id <= 0
                ):
                    continue
                tracked_ids.add(message_id)
                raw_sent_at = entry.get("sent_at")
                sent_at = (
                    float(raw_sent_at)
                    if isinstance(raw_sent_at, (int, float))
                    and not isinstance(raw_sent_at, bool)
                    else None
                )
                candidates.setdefault(message_id, sent_at)
            if has_legacy_dashboard_id:
                tracked_ids.add(legacy_id)
                candidates.setdefault(legacy_id, None)
            nothing_tracked = not candidates and not card_messages
            to_delete: list[int] = []
            queued_ids: set[int] = set()
            skipped = 0
            for message_id, sent_at in candidates.items():
                if message_id in queued_ids:
                    continue
                if sent_at is not None:
                    age = now_epoch - sent_at
                    if age < 0 or age > CLEAR_DELETE_WINDOW_SECONDS:
                        skipped += 1
                        continue
                queued_ids.add(message_id)
                to_delete.append(message_id)
            deleted = 0
            missing = 0
            failed = 0
            last_error_code: int | None = None
            last_error_description: str | None = None
            outcome_by_id: dict[int, str] = {}
            for message_id, outcome, error in self._delete_for_clear(
                to_delete
            ):
                outcome_by_id[message_id] = outcome
                if outcome == "deleted":
                    deleted += 1
                elif outcome == "missing":
                    missing += 1
                    last_error_code = error.code if error is not None else None
                    last_error_description = (
                        (error.description or "")[:160]
                        if error is not None
                        else None
                    )
                else:
                    failed += 1
                    last_error_code = error.code if error is not None else None
                    last_error_description = (
                        (error.description or "")[:160]
                        if error is not None
                        else None
                    )
            command_deleted = False
            command_id = message.get("message_id")
            if (
                isinstance(command_id, int)
                and not isinstance(command_id, bool)
                and command_id not in queued_ids
            ):
                try:
                    self.telegram.delete_message(
                        command_id, chat_id=self.config.owner_id
                    )
                    command_deleted = True
                    deleted += 1
                except TelegramError as error:
                    last_error_code = error.code
                    last_error_description = (error.description or "")[:160]
                    if _is_delete_target_benign(error):
                        missing += 1
                    else:
                        failed += 1
            elif (
                isinstance(command_id, int)
                and not isinstance(command_id, bool)
                and command_id in queued_ids
            ):
                command_deleted = (
                    outcome_by_id.get(command_id) == "deleted"
                )
            notice = self._build_clear_notice(
                deleted=deleted,
                skipped=skipped,
                missing=missing,
                failed=failed,
                nothing_tracked=nothing_tracked,
            )
            self.state.set_telegram_offset(update_id + 1)
            self.state.clear_card_messages()
            self.state.clear_dashboard()
            exchange_cleared = len(exchange_messages)
            settled_cleared = len(settled_messages)
            self.state.clear_exchange_messages()
            self.state.clear_settled_messages()
            self.state.clear_sent_messages()
            self._log(
                "clear_command",
                update_id=update_id,
                deleted=deleted,
                skipped=skipped,
                missing=missing,
                failed=failed,
                command_deleted=command_deleted,
                cards_cleared=len(card_messages),
                exchange_cleared=exchange_cleared,
                settled_cleared=settled_cleared,
                last_error_code=last_error_code,
                last_error_description=last_error_description,
                latency_ms=round((self._clock() - started) * 1000),
            )
            if self.config.dashboard_enabled:
                try:
                    self.sync_dashboard(
                        force=True,
                        sync_tracker=False,
                        notice=notice,
                        send_alerts=False,
                    )
                except Exception as error:
                    self._log(
                        "clear_dashboard_error",
                        update_id=update_id,
                        status_code=getattr(error, "code", None),
                        error=type(error).__name__,
                    )
                    self._send_clear_notice(notice)
            else:
                self._send_clear_notice(notice)
        return "cleared"

    @staticmethod
    def _settle_button_markup() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "Settle",
                        "callback_data": CHAT_SETTLE_CALLBACK,
                    }
                ]
            ]
        }

    @staticmethod
    def _settled_dismiss_markup(token: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "Dismiss",
                        "callback_data": f"{CHAT_DISMISS_PREFIX}{token}",
                    }
                ]
            ]
        }

    def _settle_exchange_locked(
        self,
        *,
        update_id: int,
        trigger: str,
        extra_message_ids: Any = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Delete tracked chat exchanges and replace any Settled summary."""
        now_epoch = self._now() if now_epoch is None else float(now_epoch)
        exchange = [
            entry
            for entry in self.state.exchange_messages()
            if isinstance(entry, dict)
            and isinstance(entry.get("message_id"), int)
            and not isinstance(entry.get("message_id"), bool)
            and entry.get("message_id") > 0
        ]
        nothing_to_settle = not exchange
        candidates: dict[int, float | None] = {}
        for entry in exchange:
            message_id = entry["message_id"]
            raw_sent_at = entry.get("sent_at")
            sent_at = (
                float(raw_sent_at)
                if isinstance(raw_sent_at, (int, float))
                and not isinstance(raw_sent_at, bool)
                else None
            )
            candidates.setdefault(message_id, sent_at)
        extra_valid: list[int] = []
        if isinstance(extra_message_ids, int) and not isinstance(
            extra_message_ids, bool
        ):
            extra_values = [extra_message_ids]
        else:
            try:
                extra_values = list(extra_message_ids or [])
            except TypeError:
                extra_values = []
        for value in extra_values:
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ):
                extra_valid.append(value)
                candidates.setdefault(value, now_epoch)
        old_settled_deleted = 0
        old_settled_missing = 0
        old_settled_failed = 0
        if not nothing_to_settle:
            settled_entries = self.state.settled_messages()
            old_settled_ids = [
                entry["message_id"]
                for entry in settled_entries
                if isinstance(entry, dict)
                and isinstance(entry.get("message_id"), int)
                and not isinstance(entry.get("message_id"), bool)
                and entry.get("message_id") > 0
            ]
            if old_settled_ids:
                for _, outcome, _error in self._delete_for_clear(
                    old_settled_ids
                ):
                    if outcome == "deleted":
                        old_settled_deleted += 1
                    elif outcome == "missing":
                        old_settled_missing += 1
                    else:
                        old_settled_failed += 1
                self.state.remove_sent_messages(old_settled_ids)
            if settled_entries:
                self.state.clear_settled_messages()

        skipped = 0
        to_delete: list[int] = []
        queued: set[int] = set()
        for message_id, sent_at in candidates.items():
            if message_id in queued:
                continue
            if sent_at is not None:
                age = now_epoch - sent_at
                if age < 0 or age > CLEAR_DELETE_WINDOW_SECONDS:
                    skipped += 1
                    continue
            queued.add(message_id)
            to_delete.append(message_id)
        deleted = 0
        missing = 0
        failed = 0
        last_error_code: int | None = None
        last_error_description: str | None = None
        outcome_by_id: dict[int, str] = {}
        if to_delete:
            for message_id, outcome, error in self._delete_for_clear(
                to_delete
            ):
                outcome_by_id[message_id] = outcome
                if outcome == "deleted":
                    deleted += 1
                elif outcome == "missing":
                    missing += 1
                    if error is not None:
                        last_error_code = error.code
                        last_error_description = (
                            error.description or ""
                        )[:160]
                else:
                    failed += 1
                    if error is not None:
                        last_error_code = error.code
                        last_error_description = (
                            error.description or ""
                        )[:160]
        self.state.clear_exchange_messages()
        if candidates:
            self.state.remove_sent_messages(list(candidates.keys()))

        summary_message_id: int | None = None
        summary_token: str | None = None
        if not nothing_to_settle:
            summary_token = secrets.token_hex(8)
            reply_markup = self._settled_dismiss_markup(summary_token)
            skipped_total = skipped + missing
            noun = "message" if deleted == 1 else "messages"
            parts = [f"<b>Settled</b> · Cleared {deleted} {noun}"]
            if skipped_total:
                parts.append(f"{skipped_total} skipped (>48h/missing)")
            if failed:
                parts.append(f"{failed} failed")
            html_text = " · ".join(parts)
            summary_error_logged = False
            try:
                summary_ids = self.telegram.send_html_message(
                    html_text,
                    chat_id=self.config.owner_id,
                    disable_notification=True,
                    reply_markup=reply_markup,
                )
            except TelegramError as error:
                summary_ids = []
                summary_error_logged = True
                self._log(
                    "settle_summary_error",
                    update_id=update_id,
                    trigger=trigger,
                    status_code=error.code,
                    error=(error.description or type(error).__name__)[
                        :160
                    ],
                )
            if summary_ids:
                summary_message_id = summary_ids[0]
                self._record_sent_ids(summary_ids, sent_at=now_epoch)
                self.state.add_settled_message(
                    summary_message_id,
                    summary_token,
                    sent_at=now_epoch,
                )
            else:
                summary_token = None
                if not summary_error_logged:
                    self._log(
                        "settle_summary_error",
                        update_id=update_id,
                        trigger=trigger,
                        status_code=None,
                        error="sendMessage returned no message_id",
                    )

        result = {
            "update_id": update_id,
            "trigger": trigger,
            "exchange_count": len(exchange),
            "deleted": deleted,
            "skipped": skipped,
            "missing": missing,
            "failed": failed,
            "old_settled_deleted": old_settled_deleted + old_settled_missing,
            "old_settled_failed": old_settled_failed,
            "summary_message_id": summary_message_id,
            "summary_token": summary_token,
            "nothing_to_settle": nothing_to_settle,
            "extra_deleted": sum(
                1
                for message_id in extra_valid
                if outcome_by_id.get(message_id) == "deleted"
            ),
            "last_error_code": last_error_code,
            "last_error_description": last_error_description,
        }
        self._log(
            "settle_noop" if nothing_to_settle else "settle_completed",
            **{k: v for k, v in result.items() if k != "summary_token"},
        )
        return result

    def _handle_settle(
        self, update_id: int, message: dict[str, Any]
    ) -> str:
        """Intercept /settle locally, clear exchanges, and post Settled."""
        started = self._clock()
        command_id = message.get("message_id")
        extra = (
            [command_id]
            if isinstance(command_id, int)
            and not isinstance(command_id, bool)
            and command_id > 0
            else None
        )
        with self._dashboard_lock:
            self.state.set_telegram_offset(update_id + 1)
            result = self._settle_exchange_locked(
                update_id=update_id,
                trigger="command",
                extra_message_ids=extra,
            )
        self._log(
            "settle_command",
            update_id=update_id,
            deleted=result.get("deleted", 0),
            skipped=result.get("skipped", 0),
            missing=result.get("missing", 0),
            failed=result.get("failed", 0),
            command_deleted=bool(result.get("extra_deleted", 0)),
            nothing_to_settle=result.get("nothing_to_settle", False),
            summary_message_id=result.get("summary_message_id"),
            latency_ms=round((self._clock() - started) * 1000),
        )
        return "settled"

    def _handle_status(
        self, update_id: int, message: dict[str, Any]
    ) -> str:
        """Intercept /status locally and send the on-demand card batch."""
        started = self._clock()
        with self._dashboard_lock:
            now_epoch = self._now()
            command_result = self._delete_status_command_message_locked(
                message, now_epoch=now_epoch
            )
            command_id = message.get("message_id")
            previous_cards = self.state.card_messages()
            dashboard = self.state.dashboard_state()
            legacy_id = dashboard.get("message_id")
            old_ids: list[int] = []
            seen_ids: set[int] = set()
            for entry in previous_cards.values():
                message_id = entry.get("message_id")
                if (
                    isinstance(message_id, int)
                    and not isinstance(message_id, bool)
                    and message_id > 0
                    and message_id != command_id
                    and message_id not in seen_ids
                ):
                    seen_ids.add(message_id)
                    old_ids.append(message_id)
            if (
                isinstance(legacy_id, int)
                and not isinstance(legacy_id, bool)
                and legacy_id > 0
                and legacy_id != command_id
                and legacy_id not in seen_ids
            ):
                seen_ids.add(legacy_id)
                old_ids.append(legacy_id)
            previous_deleted = 0
            previous_missing = 0
            previous_failed = 0
            last_error_code: int | None = command_result.get(
                "status_code"
            )
            last_error_description: str | None = command_result.get(
                "error"
            )
            removed_old_ids: list[int] = []
            for message_id, outcome, error in self._delete_for_clear(
                old_ids
            ):
                if outcome == "deleted":
                    previous_deleted += 1
                    removed_old_ids.append(message_id)
                elif outcome == "missing":
                    previous_missing += 1
                    removed_old_ids.append(message_id)
                    if error is not None:
                        last_error_code = error.code
                        last_error_description = (
                            error.description or ""
                        )[:160]
                else:
                    previous_failed += 1
                    if error is not None:
                        last_error_code = error.code
                        last_error_description = (
                            error.description or ""
                        )[:160]
                    self._log(
                        "status_batch_cleanup_error",
                        update_id=update_id,
                        message_id=message_id,
                        status_code=last_error_code,
                        error=last_error_description,
                    )
            if removed_old_ids:
                self.state.remove_sent_messages(removed_old_ids)
            self.state.clear_card_messages()
            self.state.clear_dashboard()
            self.state.set_telegram_offset(update_id + 1)
            timeout = min(
                self.config.tracker_timeout,
                STATUS_TRACKER_SYNC_TIMEOUT,
            )
            item_count = 0
            message_ids: list[int] = []
            try:
                item_count, message_ids = self._send_status_batch_locked(
                    sync_tracker=True,
                    timeout=timeout,
                    sent_at=now_epoch,
                )
            except Exception as error:
                last_error_code = getattr(error, "code", None)
                last_error_description = (
                    getattr(error, "description", "")
                    or type(error).__name__
                )[:160]
                self._log(
                    "status_command_error",
                    update_id=update_id,
                    status_code=last_error_code,
                    error=last_error_description,
                )
            self._log(
                "status_command",
                update_id=update_id,
                command_deleted=bool(command_result.get("deleted")),
                command_skipped_old=bool(
                    command_result.get("skipped_old")
                ),
                command_missing=bool(command_result.get("missing")),
                previous_cards_deleted=previous_deleted,
                previous_cards_missing=previous_missing,
                previous_cards_failed=previous_failed,
                item_count=item_count,
                card_count=len(message_ids),
                message_ids=message_ids,
                last_error_code=last_error_code,
                last_error_description=last_error_description,
                latency_ms=round((self._clock() - started) * 1000),
            )
        return "status"

    def _handle_start(
        self, update_id: int, message: dict[str, Any]
    ) -> str:
        """Intercept /start locally, clear old cards, and re-send the set."""
        started = self._clock()
        with self._dashboard_lock:
            command_deleted = False
            cards_deleted = 0
            cards_missing = 0
            cards_failed = 0
            last_error_code: int | None = None
            last_error_description: str | None = None
            command_id = message.get("message_id")
            if isinstance(command_id, int) and not isinstance(command_id, bool):
                try:
                    self.telegram.delete_message(
                        command_id, chat_id=self.config.owner_id
                    )
                    command_deleted = True
                except TelegramError as error:
                    last_error_code = error.code
                    last_error_description = (error.description or "")[:160]
            card_messages = self.state.card_messages()
            dashboard = self.state.dashboard_state()
            legacy_id = dashboard.get("message_id")
            old_card_ids: list[int] = []
            seen_ids: set[int] = set()
            for entry in card_messages.values():
                message_id = entry.get("message_id")
                if (
                    isinstance(message_id, int)
                    and not isinstance(message_id, bool)
                    and message_id > 0
                    and message_id != command_id
                    and message_id not in seen_ids
                ):
                    seen_ids.add(message_id)
                    old_card_ids.append(message_id)
            if (
                isinstance(legacy_id, int)
                and not isinstance(legacy_id, bool)
                and legacy_id > 0
                and legacy_id != command_id
                and legacy_id not in seen_ids
            ):
                seen_ids.add(legacy_id)
                old_card_ids.append(legacy_id)
            for _, outcome, error in self._delete_for_clear(old_card_ids):
                if outcome == "deleted":
                    cards_deleted += 1
                elif outcome == "missing":
                    cards_missing += 1
                    last_error_code = (
                        error.code if error is not None else None
                    )
                    last_error_description = (
                        (error.description or "")[:160]
                        if error is not None
                        else None
                    )
                else:
                    cards_failed += 1
                    last_error_code = (
                        error.code if error is not None else None
                    )
                    last_error_description = (
                        (error.description or "")[:160]
                        if error is not None
                        else None
                    )
            if old_card_ids:
                self.state.remove_sent_messages(old_card_ids)
            self.state.clear_card_messages()
            self.state.clear_dashboard()
            self.state.set_telegram_offset(update_id + 1)
            dashboard_action = "disabled"
            if self.config.dashboard_enabled:
                try:
                    dashboard_action = self.sync_dashboard(
                        force=True,
                        sync_tracker=False,
                        send_alerts=False,
                    )
                except Exception as error:
                    dashboard_action = "error"
                    self._log(
                        "start_dashboard_error",
                        update_id=update_id,
                        status_code=getattr(error, "code", None),
                        error=type(error).__name__,
                    )
            else:
                try:
                    help_ids = self.telegram.send_html_message(
                        START_HELP_HTML,
                        chat_id=self.config.owner_id,
                        disable_notification=True,
                    )
                except Exception as error:
                    help_ids = []
                    self._log(
                        "start_help_error",
                        update_id=update_id,
                        status_code=getattr(error, "code", None),
                        error=type(error).__name__,
                    )
                if help_ids:
                    self._record_sent_ids(help_ids)
                    dashboard_action = "help"
                else:
                    dashboard_action = "disabled"
            self._log(
                "start_command",
                update_id=update_id,
                command_deleted=command_deleted,
                cards_deleted=cards_deleted,
                cards_missing=cards_missing,
                cards_failed=cards_failed,
                last_error_code=last_error_code,
                last_error_description=last_error_description,
                dashboard_action=dashboard_action,
                latency_ms=round((self._clock() - started) * 1000),
            )
        return "started"

    # -- inbound --------------------------------------------------------

    def is_owner_dm(self, message: dict[str, Any]) -> bool:
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return False
        if chat.get("type") != "private":
            return False
        if sender.get("is_bot"):
            return False
        owner = str(self.config.owner_id)
        return (
            str(chat.get("id")) == owner
            and str(sender.get("id")) == owner
        )

    def is_owner_callback_query(self, callback: dict[str, Any]) -> bool:
        if not isinstance(callback, dict):
            return False
        sender = callback.get("from")
        message = callback.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(sender, dict) or sender.get("is_bot"):
            return False
        if not isinstance(chat, dict) or chat.get("type") != "private":
            return False
        owner = str(self.config.owner_id)
        return (
            str(sender.get("id")) == owner
            and str(chat.get("id")) == owner
        )

    def _answer_callback_query(
        self,
        callback_query_id: Any,
        text: str,
        *,
        update_id: int,
    ) -> bool:
        if (
            not isinstance(callback_query_id, (str, int))
            or isinstance(callback_query_id, bool)
            or not str(callback_query_id).strip()
        ):
            return False
        try:
            self.telegram.answer_callback_query(
                str(callback_query_id), text=text
            )
            return True
        except Exception as error:
            self._log(
                "callback_answer_error",
                update_id=update_id,
                status_code=getattr(error, "code", None),
                error=(
                    getattr(error, "description", "")
                    or type(error).__name__
                )[:160],
            )
            return False

    def _delete_item_card_locked(
        self,
        card_key: str | None,
        card_entry: dict[str, Any] | None,
        callback_message_id: int | None,
    ) -> bool:
        """Delete one dismissed item card, pruning stale state safely."""
        message_id: int | None = None
        if card_entry is not None:
            raw_id = card_entry.get("message_id")
            if (
                isinstance(raw_id, int)
                and not isinstance(raw_id, bool)
                and raw_id > 0
            ):
                message_id = raw_id
        elif callback_message_id is not None:
            message_id = callback_message_id
        if message_id is None:
            if card_key:
                self.state.remove_card_message(card_key)
            return False
        deleted = False
        outcome = "deleted"
        status_code: int | None = None
        error_desc: str | None = None
        try:
            self.telegram.delete_message(
                message_id, chat_id=self.config.owner_id
            )
            deleted = True
        except TelegramError as error:
            status_code = error.code
            error_desc = (error.description or "")[:160]
            if _is_delete_target_benign(error):
                outcome = "pruned"
                deleted = True
            elif error.permanent:
                outcome = "pruned_permanent"
                deleted = True
            else:
                self._log(
                    "dashboard_card_delete_error",
                    card_key=card_key,
                    message_id=message_id,
                    status_code=status_code,
                    error=error_desc,
                    transient=True,
                )
        if deleted:
            if card_key and card_entry is not None:
                self.state.remove_card_message(card_key)
            self.state.remove_sent_messages([message_id])
            self._log(
                "dashboard_card_deleted",
                card_key=card_key,
                kind="item",
                message_id=message_id,
                outcome=outcome,
                status_code=status_code,
                error=error_desc,
            )
        return deleted

    def _handle_callback_query(
        self, update_id: int, callback: dict[str, Any]
    ) -> str:
        started = self._clock()
        if not self.is_owner_callback_query(callback):
            message = callback.get("message")
            chat = (
                message.get("chat")
                if isinstance(message, dict)
                and isinstance(message.get("chat"), dict)
                else {}
            )
            self.state.set_telegram_offset(update_id + 1)
            self._log(
                "ignored_update",
                update_id=update_id,
                chat_type=chat.get("type"),
                reason="not_owner_dm",
                callback_query=True,
            )
            return "ignored"
        callback_id = callback.get("id")
        raw_data = callback.get("data")
        data = raw_data if isinstance(raw_data, str) else ""
        message = callback.get("message")
        message = message if isinstance(message, dict) else {}
        raw_callback_message_id = message.get("message_id")
        callback_message_id = (
            raw_callback_message_id
            if isinstance(raw_callback_message_id, int)
            and not isinstance(raw_callback_message_id, bool)
            and raw_callback_message_id > 0
            else None
        )
        if data == attention.CARD_REFRESH_CALLBACK:
            answered = self._answer_callback_query(
                callback_id, "Refreshed", update_id=update_id
            )
            dashboard_action = "error"
            with self._dashboard_lock:
                self.state.set_telegram_offset(update_id + 1)
                try:
                    if self.config.dashboard_enabled:
                        dashboard_action = self.sync_dashboard(
                            force=True, sync_tracker=True
                        )
                    else:
                        timeout = min(
                            self.config.tracker_timeout,
                            STATUS_TRACKER_SYNC_TIMEOUT,
                        )
                        if self.state.card_messages():
                            dashboard_action = (
                                self._sync_status_cards_locked(
                                    sync_tracker=True,
                                    force=True,
                                    timeout=timeout,
                                )
                            )
                        else:
                            _, sent_ids = (
                                self._send_status_batch_locked(
                                    sync_tracker=True,
                                    timeout=timeout,
                                )
                            )
                            dashboard_action = (
                                "created" if sent_ids else "error"
                            )
                except Exception as error:
                    dashboard_action = "error"
                    self._log(
                        "callback_sync_error",
                        update_id=update_id,
                        action="refresh",
                        status_code=getattr(error, "code", None),
                        error=type(error).__name__,
                    )
            self._log(
                "callback_query",
                update_id=update_id,
                action="refresh",
                answered=answered,
                dashboard_action=dashboard_action,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "callback"
        if data.startswith(attention.CARD_DISMISS_PREFIX):
            token = data[len(attention.CARD_DISMISS_PREFIX) :]
            item_id = self.state.callback_token_item(token) if token else None
            existing_item = None
            if item_id:
                try:
                    existing_item = attention.get_item(
                        item_id, state_file=self._attention_path
                    )
                except Exception:
                    existing_item = None
                if existing_item is not None:
                    dismissal = self.state.dismissals().get(item_id)
                    if (
                        dismissal is not None
                        and dismissal.get("fingerprint")
                        == attention.dismissal_fingerprint(existing_item)
                    ):
                        existing_item = None
            answer_text = (
                "Done — removed"
                if existing_item is not None
                else "Item already cleared"
            )
            answered = self._answer_callback_query(
                callback_id, answer_text, update_id=update_id
            )
            resolved = False
            card_deleted = False
            dashboard_action = "unchanged"
            with self._dashboard_lock:
                self.state.set_telegram_offset(update_id + 1)
                now_epoch = self._now()
                cards = self.state.card_messages()
                card_key = (
                    f"{attention.CARD_ITEM_PREFIX}{item_id}"
                    if item_id
                    else None
                )
                card_entry = (
                    cards.get(card_key) if card_key is not None else None
                )
                if card_entry is None and token:
                    for key, entry in cards.items():
                        if entry.get("token") == token:
                            card_key = key
                            card_entry = entry
                            break
                current_item = None
                if item_id:
                    try:
                        current_item = attention.get_item(
                            item_id, state_file=self._attention_path
                        )
                    except Exception:
                        current_item = None
                if current_item is not None:
                    dismissal = self.state.dismissals().get(item_id)
                    if (
                        dismissal is not None
                        and dismissal.get("fingerprint")
                        == attention.dismissal_fingerprint(current_item)
                    ):
                        current_item = None
                dismissal_set = False
                item_source = ""
                if current_item is not None and item_id:
                    item_source = str(current_item.get("source") or "")
                    self.state.set_dismissal(
                        item_id,
                        attention.dismissal_fingerprint(current_item),
                        dismissed_at=now_epoch,
                        source=item_source,
                        item_created_at=str(
                            current_item.get("created_at") or ""
                        ),
                    )
                    dismissal_set = True
                if card_entry is not None or callback_message_id is not None:
                    card_deleted = self._delete_item_card_locked(
                        card_key, card_entry, callback_message_id
                    )
                if (
                    dismissal_set
                    and item_id
                    and (
                        item_id.startswith("notify-")
                        or item_source in {"notify", "assistant-notify"}
                    )
                ):
                    resolved = attention.resolve_item(
                        item_id, state_file=self._attention_path
                    )
                try:
                    if self.config.dashboard_enabled:
                        dashboard_action = self.sync_dashboard(
                            force=False,
                            sync_tracker=False,
                            send_alerts=False,
                        )
                    elif self.state.card_messages():
                        dashboard_action = (
                            self._sync_status_cards_locked(
                                sync_tracker=False, force=False
                            )
                        )
                    else:
                        dashboard_action = "disabled"
                except Exception as error:
                    dashboard_action = "error"
                    self._log(
                        "callback_sync_error",
                        update_id=update_id,
                        action="dismiss",
                        status_code=getattr(error, "code", None),
                        error=type(error).__name__,
                    )
            self._log(
                "callback_query",
                update_id=update_id,
                action="dismiss",
                item_id=item_id,
                resolved=resolved,
                card_deleted=card_deleted,
                answered=answered,
                dashboard_action=dashboard_action,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "callback"
        if data == CHAT_SETTLE_CALLBACK:
            has_exchange = bool(self.state.exchange_messages())
            answer_text = "Settled" if has_exchange else "Nothing to settle"
            answered = self._answer_callback_query(
                callback_id, answer_text, update_id=update_id
            )
            with self._dashboard_lock:
                self.state.set_telegram_offset(update_id + 1)
                extra = (
                    [callback_message_id]
                    if has_exchange and callback_message_id is not None
                    else None
                )
                result = self._settle_exchange_locked(
                    update_id=update_id,
                    trigger="callback",
                    extra_message_ids=extra,
                )
            self._log(
                "callback_query",
                update_id=update_id,
                action="settle",
                answered=answered,
                exchange_count=result.get("exchange_count", 0),
                deleted=result.get("deleted", 0),
                skipped=result.get("skipped", 0),
                missing=result.get("missing", 0),
                failed=result.get("failed", 0),
                summary_message_id=result.get("summary_message_id"),
                nothing_to_settle=result.get("nothing_to_settle", False),
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "callback"
        if data.startswith(CHAT_DISMISS_PREFIX):
            token = data[len(CHAT_DISMISS_PREFIX) :]
            matched_entry: dict[str, Any] | None = None
            for entry in self.state.settled_messages():
                if not isinstance(entry, dict):
                    continue
                if token and entry.get("token") == token:
                    matched_entry = entry
                    break
                if (
                    matched_entry is None
                    and callback_message_id is not None
                    and entry.get("message_id") == callback_message_id
                ):
                    matched_entry = entry
            if matched_entry is None:
                answered = self._answer_callback_query(
                    callback_id, "Already dismissed", update_id=update_id
                )
                self.state.set_telegram_offset(update_id + 1)
                self._log(
                    "callback_query",
                    update_id=update_id,
                    action="dismiss_settled",
                    matched=False,
                    answered=answered,
                    latency_ms=round(
                        (self._clock() - started) * 1000
                    ),
                )
                return "callback"
            message_id = matched_entry.get("message_id")
            answered = self._answer_callback_query(
                callback_id, "Dismissed", update_id=update_id
            )
            outcome = "deleted"
            status_code: int | None = None
            error_desc: str | None = None
            with self._dashboard_lock:
                self.state.set_telegram_offset(update_id + 1)
                if (
                    isinstance(message_id, int)
                    and not isinstance(message_id, bool)
                    and message_id > 0
                ):
                    try:
                        self.telegram.delete_message(
                            message_id, chat_id=self.config.owner_id
                        )
                    except TelegramError as error:
                        status_code = error.code
                        error_desc = (error.description or "")[:160]
                        if _is_delete_target_benign(error):
                            outcome = "missing"
                        else:
                            outcome = "failed"
                            self._log(
                                "settled_dismiss_error",
                                update_id=update_id,
                                message_id=message_id,
                                status_code=status_code,
                                error=error_desc,
                            )
                    self.state.remove_settled_messages([message_id])
                    self.state.remove_sent_messages([message_id])
            self._log(
                "callback_query",
                update_id=update_id,
                action="dismiss_settled",
                matched=True,
                message_id=message_id,
                outcome=outcome,
                status_code=status_code,
                error=error_desc,
                answered=answered,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "callback"
        answered = self._answer_callback_query(
            callback_id, "Unknown action", update_id=update_id
        )
        self.state.set_telegram_offset(update_id + 1)
        self._log(
            "callback_query",
            update_id=update_id,
            action="unknown",
            answered=answered,
            latency_ms=round((self._clock() - started) * 1000),
        )
        return "callback"

    @staticmethod
    def has_media(message: dict[str, Any]) -> bool:
        return any(message.get(key) for key in MEDIA_KEYS)

    def process_update(self, update: dict[str, Any]) -> str:
        update_id = update.get("update_id")
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            self._log("ignored_update", reason="invalid_update_id")
            return "ignored"
        offset = self.state.telegram_offset()
        if update_id < offset:
            self._log(
                "duplicate_update",
                update_id=update_id,
                telegram_offset=offset,
            )
            return "duplicate"
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return self._handle_callback_query(update_id, callback)
        message = update.get("message")
        if not isinstance(message, dict):
            self.state.set_telegram_offset(update_id + 1)
            self._log(
                "ignored_update",
                update_id=update_id,
                reason="not_message",
            )
            return "ignored"
        if not self.is_owner_dm(message):
            chat = message.get("chat") or {}
            self.state.set_telegram_offset(update_id + 1)
            self._log(
                "ignored_update",
                update_id=update_id,
                chat_id=chat.get("id"),
                chat_type=chat.get("type"),
                reason="not_owner_dm",
            )
            return "ignored"
        text = message.get("text")
        if isinstance(text, str) and text.strip():
            if is_start_command(text):
                return self._handle_start(update_id, message)
            if is_clear_command(text):
                return self._handle_clear(update_id, message)
            if is_settle_command(text):
                return self._handle_settle(update_id, message)
            if is_status_command(text):
                return self._handle_status(update_id, message)
            self._record_incoming_exchange(message)
            return self._forward_inbound_text(update_id, text)
        self._record_incoming_exchange(message)
        media = extract_supported_media(message, update_id)
        if media is not None:
            return self._forward_inbound_media(update_id, media)
        if self.has_media(message):
            return self._send_media_notice(update_id)
        self.state.set_telegram_offset(update_id + 1)
        self._log(
            "ignored_update",
            update_id=update_id,
            reason="unsupported_message",
        )
        return "ignored"

    def _notify_media_rejected(
        self,
        update_id: int,
        media: InboundMedia,
        reason: str,
        reply_text: str,
        started: float,
    ) -> str:
        message_ids: list[int] = []
        try:
            message_ids = self.telegram.send_message(
                reply_text, chat_id=self.config.owner_id
            )
        except TelegramError as error:
            if not error.permanent:
                self._log(
                    "inbound_media_error",
                    update_id=update_id,
                    media_kind=media.kind,
                    mime_type=media.mime_type,
                    size_bytes=media.file_size,
                    status_code=error.code,
                    error="notify_transient_error",
                    retry=True,
                    latency_ms=round((self._clock() - started) * 1000),
                )
                return "retry"
        else:
            if message_ids:
                self._record_sent_ids(message_ids)
                self._record_exchange_ids(message_ids, direction="out")
        self.state.set_telegram_offset(update_id + 1)
        self._log(
            "inbound_media_rejected",
            update_id=update_id,
            media_kind=media.kind,
            mime_type=media.mime_type,
            size_bytes=media.file_size,
            reason=reason,
            latency_ms=round((self._clock() - started) * 1000),
        )
        return "media_rejected"

    def _forward_inbound_media(
        self, update_id: int, media: InboundMedia
    ) -> str:
        started = self._clock()
        request_id = f"tg-{update_id}"
        mime_type = media.mime_type
        file_name = media.file_name
        size_bytes = media.file_size

        if size_bytes is not None and size_bytes > TELEGRAM_MAX_FILE_BYTES:
            return self._notify_media_rejected(
                update_id,
                media,
                "too_large",
                "That file is too large. Telegram bots can only download "
                "files up to 20 MiB.",
                started,
            )
        if size_bytes == 0:
            return self._notify_media_rejected(
                update_id,
                media,
                "empty",
                "That file appears to be empty, so I couldn't forward it.",
                started,
            )

        try:
            file_info = self.telegram.get_file(media.file_id)
            reported_size = _optional_nonneg_int(file_info.get("file_size"))
            if reported_size is not None:
                size_bytes = reported_size
                if reported_size > TELEGRAM_MAX_FILE_BYTES:
                    raise MediaRejectedError(
                        "too_large",
                        "That file is too large. Telegram bots can only "
                        "download files up to 20 MiB.",
                    )
                if reported_size == 0:
                    raise MediaRejectedError(
                        "empty",
                        "That file appears to be empty, so I couldn't "
                        "forward it.",
                    )
            file_path = file_info.get("file_path")
            if not isinstance(file_path, str) or not file_path.strip():
                raise TelegramError(
                    "getFile", code=400, description="missing file_path"
                )
            file_name, mime_type = _refine_media_metadata(media, file_path)
            data = self.telegram.download_file(
                file_path, max_bytes=TELEGRAM_MAX_FILE_BYTES
            )
            size_bytes = len(data)
            attachment_type = resolve_attachment_type(
                media.kind, mime_type, size_bytes
            )
            prepared = self.mcp.prepare_attachment_upload(
                attachment_type=attachment_type,
                name=file_name,
                mime_type=mime_type,
                size_bytes=size_bytes,
            )
            attachment_id = prepared.get("attachmentId")
            if not isinstance(attachment_id, str) or not attachment_id:
                raise MCPError(
                    status=None,
                    message="prepare_upload returned no attachmentId",
                    transient=True,
                )
            self.mcp.upload_attachment_bytes(
                prepared, data, mime_type=mime_type
            )
            result = self.mcp.send_thread_attachments(
                thread_id=self.config.thread_id,
                message=default_media_message(
                    media.kind, file_name, media.caption
                ),
                attachments=[
                    {
                        "type": attachment_type,
                        "id": attachment_id,
                        "name": file_name,
                        "mimeType": mime_type,
                        "sizeBytes": size_bytes,
                    }
                ],
                client_request_id=request_id,
            )
        except MediaRejectedError as error:
            return self._notify_media_rejected(
                update_id,
                InboundMedia(
                    kind=media.kind,
                    file_id=media.file_id,
                    file_name=file_name,
                    mime_type=mime_type,
                    file_size=size_bytes,
                    duration=media.duration,
                    caption=media.caption,
                ),
                error.reason,
                error.reply_text,
                started,
            )
        except TelegramError as error:
            if (
                error.code == 400
                and "file is too big" in (error.description or "").lower()
            ):
                return self._notify_media_rejected(
                    update_id,
                    media,
                    "too_large",
                    "That file is too large. Telegram bots can only download "
                    "files up to 20 MiB.",
                    started,
                )
            if error.permanent:
                self.state.set_telegram_offset(update_id + 1)
                self._log(
                    "inbound_media_error",
                    update_id=update_id,
                    media_kind=media.kind,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    status_code=error.code,
                    error=(error.description or "")[:160],
                    retry=False,
                    latency_ms=round((self._clock() - started) * 1000),
                )
                return "error"
            self._log(
                "inbound_media_error",
                update_id=update_id,
                media_kind=media.kind,
                mime_type=mime_type,
                size_bytes=size_bytes,
                status_code=error.code,
                error=(error.description or "")[:160],
                retry=True,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "retry"
        except MCPToolError as error:
            self.state.set_telegram_offset(update_id + 1)
            self._log(
                "inbound_media_error",
                update_id=update_id,
                media_kind=media.kind,
                mime_type=mime_type,
                size_bytes=size_bytes,
                status="tool_error",
                error=error.message[:160],
                retry=False,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "error"
        except MCPError as error:
            if not error.transient and error.status in {400, 404, 405, 422}:
                self.state.set_telegram_offset(update_id + 1)
                self._log(
                    "inbound_media_error",
                    update_id=update_id,
                    media_kind=media.kind,
                    mime_type=mime_type,
                    size_bytes=size_bytes,
                    status=error.status,
                    error=error.message[:160],
                    retry=False,
                    latency_ms=round((self._clock() - started) * 1000),
                )
                return "error"
            self._log(
                "inbound_media_error",
                update_id=update_id,
                media_kind=media.kind,
                mime_type=mime_type,
                size_bytes=size_bytes,
                status=error.status,
                error=error.message[:160],
                retry=True,
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "retry"

        previous_channel = self.state.active_channel()
        channel_changed = self.state.record_bridge_inbound(
            result.get("messageId"),
            result.get("runId"),
        )
        self.state.set_telegram_offset(update_id + 1)
        if channel_changed:
            self._log(
                "active_channel_changed",
                from_channel=previous_channel,
                to_channel="telegram",
                reason="telegram_inbound_media",
                update_id=update_id,
                message_id=result.get("messageId"),
                run_id=result.get("runId"),
            )
        self.write_health(active_channel="telegram")
        log_fields: dict[str, Any] = {
            "update_id": update_id,
            "client_request_id": request_id,
            "media_kind": media.kind,
            "attachment_type": attachment_type,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "message_id": result.get("messageId"),
            "run_id": result.get("runId"),
            "status": result.get("status"),
            "latency_ms": round((self._clock() - started) * 1000),
        }
        if media.duration is not None:
            log_fields["duration_s"] = media.duration
        self._log("inbound_media_forwarded", **log_fields)
        return "forwarded"

    def _forward_inbound_text(
        self, update_id: int, text: str
    ) -> str:
        started = self._clock()
        request_id = f"tg-{update_id}"
        try:
            result = self.mcp.call_tool(
                "t3_thread_send",
                {
                    "threadId": self.config.thread_id,
                    "message": text,
                    "mode": "auto",
                    "clientRequestId": request_id,
                },
            )
        except MCPToolError as error:
            self.state.set_telegram_offset(update_id + 1)
            self._log(
                "inbound_error",
                update_id=update_id,
                status="tool_error",
                error=error.message[:160],
                char_count=len(text),
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "error"
        except MCPError as error:
            if (
                not error.transient
                and error.status in {400, 404, 405, 422}
            ):
                self.state.set_telegram_offset(update_id + 1)
                self._log(
                    "inbound_error",
                    update_id=update_id,
                    status=error.status,
                    error=error.message[:160],
                    char_count=len(text),
                    latency_ms=round((self._clock() - started) * 1000),
                )
                return "error"
            self._log(
                "inbound_retry",
                update_id=update_id,
                status=error.status,
                error=error.message[:160],
                char_count=len(text),
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "retry"
        previous_channel = self.state.active_channel()
        channel_changed = self.state.record_bridge_inbound(
            result.get("messageId"),
            result.get("runId"),
        )
        self.state.set_telegram_offset(update_id + 1)
        if channel_changed:
            self._log(
                "active_channel_changed",
                from_channel=previous_channel,
                to_channel="telegram",
                reason="telegram_inbound_text",
                update_id=update_id,
                message_id=result.get("messageId"),
                run_id=result.get("runId"),
            )
        self.write_health(active_channel="telegram")
        self._log(
            "inbound_forwarded",
            update_id=update_id,
            client_request_id=request_id,
            message_id=result.get("messageId"),
            delivery=result.get("delivery"),
            status=result.get("status"),
            char_count=len(text),
            latency_ms=round((self._clock() - started) * 1000),
        )
        return "forwarded"

    def _send_media_notice(self, update_id: int) -> str:
        started = self._clock()
        try:
            ids = self.telegram.send_message(
                MEDIA_NOTICE, chat_id=self.config.owner_id
            )
        except TelegramError as error:
            if error.permanent:
                self.state.set_telegram_offset(update_id + 1)
                self._log(
                    "media_notice_error",
                    update_id=update_id,
                    status_code=error.code,
                    status="permanent_error",
                    latency_ms=round((self._clock() - started) * 1000),
                )
                return "error"
            self._log(
                "media_notice_retry",
                update_id=update_id,
                status_code=error.code,
                status="transient_error",
                latency_ms=round((self._clock() - started) * 1000),
            )
            return "retry"
        if ids:
            self._record_sent_ids(ids)
            self._record_exchange_ids(ids, direction="out")
        self.state.set_telegram_offset(update_id + 1)
        self._log(
            "media_notice_sent",
            update_id=update_id,
            status="sent",
            message_ids=ids,
            char_count=len(MEDIA_NOTICE),
            latency_ms=round((self._clock() - started) * 1000),
        )
        return "media_notice"

    def _sleep_or_stop(
        self, stop_event: threading.Event, delay: float
    ) -> None:
        if delay <= 0:
            return
        stop_event.wait(delay)

    def run_inbound(self, stop_event: threading.Event) -> None:
        backoff = self.config.backoff_base
        last_log: float | None = None
        while not stop_event.is_set():
            try:
                offset = self.state.telegram_offset()
                updates = self.telegram.get_updates(
                    offset=offset,
                    timeout=self.config.long_poll_timeout,
                )
                retry = False
                for update in updates:
                    result = self.process_update(update)
                    if result == "retry":
                        retry = True
                        break
                now = self._clock()
                if retry:
                    self.write_health(
                        inbound_ok=False,
                        telegram_offset=self.state.telegram_offset(),
                    )
                    self._sleep_or_stop(stop_event, backoff)
                    backoff = min(
                        backoff * 2, self.config.max_backoff
                    )
                    continue
                backoff = self.config.backoff_base
                self.write_health(
                    inbound_ok=True,
                    last_inbound_poll=now,
                    telegram_offset=self.state.telegram_offset(),
                )
                if (
                    last_log is None
                    or now - last_log >= self.config.status_log_interval
                ):
                    self._log(
                        "inbound_poll_ok",
                        offset=self.state.telegram_offset(),
                        updates=len(updates),
                        idle=not updates,
                    )
                    last_log = now
            except TelegramError as error:
                self.write_health(inbound_ok=False)
                self._log(
                    "inbound_poll_error",
                    status_code=error.code,
                    error=(error.description or "")[:160],
                )
                delay = backoff
                if error.retry_after is not None:
                    delay = max(
                        delay, min(float(error.retry_after), 30.0)
                    )
                self._sleep_or_stop(stop_event, delay)
                backoff = min(backoff * 2, self.config.max_backoff)
            except Exception as error:
                self.write_health(inbound_ok=False)
                self._log(
                    "inbound_poll_error",
                    error=type(error).__name__,
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)

    # -- outbound -------------------------------------------------------

    def seed_outbound_cursor(self) -> int:
        existing = self.state.outbound_cursor(self.config.thread_id)
        if existing is not None:
            self.write_health(
                active_channel=self.state.active_channel(),
                outbound_seeded=True,
                outbound_cursor=existing,
            )
            return existing
        started = self._clock()
        data = self.mcp.call_tool(
            "t3_thread_read",
            {
                "threadId": self.config.thread_id,
                "view": "activity",
                "limit": 1,
                "maxCharsPerItem": 1,
            },
        )
        items = data.get("items") if isinstance(data, dict) else []
        positions = [
            item["position"]
            for item in (items or [])
            if isinstance(item, dict)
            and isinstance(item.get("position"), int)
            and not isinstance(item.get("position"), bool)
        ]
        cursor = max(positions) if positions else -1
        previous_channel = self.state.active_channel()
        self.state.seed_outbound(self.config.thread_id, cursor)
        active_channel = self.state.active_channel()
        if active_channel != previous_channel:
            self._log(
                "active_channel_changed",
                from_channel=previous_channel,
                to_channel=active_channel,
                reason="thread_repoint_seed",
                thread_id=self.config.thread_id,
                cursor=cursor,
            )
        self.write_health(
            active_channel=active_channel,
            outbound_seeded=True,
            outbound_cursor=cursor,
        )
        self._log(
            "outbound_cursor_seeded",
            thread_id=self.config.thread_id,
            cursor=cursor,
            active_channel=active_channel,
            items_scanned=len(positions),
            latency_ms=round((self._clock() - started) * 1000),
        )
        return cursor

    def _read_full_item_text(self, item: dict[str, Any]) -> str:
        text = item.get("text")
        parts = [text if isinstance(text, str) else ""]
        if not item.get("textTruncated"):
            return parts[0]
        item_id = item.get("itemId")
        next_offset = item.get("nextTextOffset")
        if (
            not isinstance(item_id, str)
            or not isinstance(next_offset, int)
            or isinstance(next_offset, bool)
        ):
            return parts[0]
        offset = next_offset
        for _ in range(32):
            data = self.mcp.call_tool(
                "t3_thread_read",
                {
                    "threadId": self.config.thread_id,
                    "itemId": item_id,
                    "textOffset": offset,
                    "maxCharsPerItem": self.config.max_chars_per_item,
                },
            )
            items = data.get("items") if isinstance(data, dict) else []
            matching: dict[str, Any] | None = None
            for candidate in items or []:
                if (
                    isinstance(candidate, dict)
                    and candidate.get("itemId") == item_id
                ):
                    matching = candidate
                    break
            if matching is None and items and isinstance(items[0], dict):
                matching = items[0]
            if matching is None:
                break
            chunk = matching.get("text")
            if isinstance(chunk, str) and chunk:
                parts.append(chunk)
            if not matching.get("textTruncated"):
                break
            new_offset = matching.get("nextTextOffset")
            if (
                not isinstance(new_offset, int)
                or isinstance(new_offset, bool)
                or new_offset <= offset
            ):
                break
            offset = new_offset
        return "".join(parts)

    def poll_outbound_once(self) -> int:
        thread_id = self.config.thread_id
        cursor = self.seed_outbound_cursor()
        forwarded = 0
        while True:
            page_start_cursor = cursor
            data = self.mcp.call_tool(
                "t3_thread_read",
                {
                    "threadId": thread_id,
                    "view": "messages",
                    "afterPosition": cursor,
                    "limit": MAX_PAGE_ITEMS,
                    "maxCharsPerItem": self.config.max_chars_per_item,
                },
            )
            items = data.get("items") if isinstance(data, dict) else []
            if not isinstance(items, list):
                items = []
            valid_items = [
                item
                for item in items
                if isinstance(item, dict)
                and isinstance(item.get("position"), int)
                and not isinstance(item.get("position"), bool)
            ]
            valid_items.sort(key=lambda item: item["position"])
            pending = False
            progressed = False
            for item in valid_items:
                position = item["position"]
                if position <= cursor:
                    continue
                item_type = item.get("type")
                item_id = (
                    item.get("itemId")
                    if isinstance(item.get("itemId"), str)
                    else None
                )
                if item_type == "user_message":
                    if (
                        not self.state.is_bridge_originated(item)
                        and is_human_t3_user_message(item)
                    ):
                        previous_channel = self.state.active_channel()
                        if self.state.set_active_channel("t3"):
                            self._log(
                                "active_channel_changed",
                                from_channel=previous_channel,
                                to_channel="t3",
                                reason="t3_user_message",
                                item_id=item_id,
                                position=position,
                            )
                        self.write_health(active_channel="t3")
                    cursor = position
                    self.state.advance_outbound(thread_id, cursor)
                    progressed = True
                    continue
                if (
                    item_type != "assistant_message"
                    or item.get("subagentId") is not None
                    or item.get("visibility") not in (None, "local")
                ):
                    cursor = position
                    self.state.advance_outbound(thread_id, cursor)
                    progressed = True
                    continue
                status = item.get("status")
                if status in NON_TERMINAL_STATUSES:
                    pending = True
                    self.write_health(outbound_pending_position=position)
                    break
                if status not in (None, "completed"):
                    cursor = position
                    self.state.advance_outbound(
                        thread_id, cursor, item_id
                    )
                    progressed = True
                    continue
                if item_id and self.state.is_seen(item_id):
                    cursor = position
                    self.state.advance_outbound(thread_id, cursor)
                    progressed = True
                    continue
                active_channel = self.state.active_channel()
                if active_channel != "telegram":
                    cursor = position
                    self.state.advance_outbound(
                        thread_id, cursor, item_id
                    )
                    progressed = True
                    self._log(
                        "outbound_suppressed",
                        reason="active_channel_t3",
                        active_channel=active_channel,
                        item_id=item_id,
                        position=position,
                    )
                    continue
                started = self._clock()
                text = self._read_full_item_text(item)
                if not text or not text.strip():
                    cursor = position
                    self.state.advance_outbound(
                        thread_id, cursor, item_id
                    )
                    progressed = True
                    continue
                if attention.is_routine_status_text(text):
                    cursor = position
                    self.state.advance_outbound(
                        thread_id, cursor, item_id
                    )
                    progressed = True
                    self._log(
                        "outbound_suppressed",
                        reason="routine_status",
                        active_channel=active_channel,
                        item_id=item_id,
                        position=position,
                    )
                    continue
                try:
                    ids = self.telegram.send_message(
                        text,
                        chat_id=self.config.owner_id,
                        reply_markup=self._settle_button_markup(),
                        reply_markup_last=True,
                    )
                except TelegramError as error:
                    if error.permanent:
                        self._log(
                            "outbound_send_error",
                            item_id=item_id,
                            status_code=error.code,
                            status="permanent_error",
                            char_count=len(text),
                            latency_ms=round(
                                (self._clock() - started) * 1000
                            ),
                        )
                        cursor = position
                        self.state.advance_outbound(
                            thread_id, cursor, item_id
                        )
                        progressed = True
                        continue
                    self._log(
                        "outbound_retry",
                        item_id=item_id,
                        status_code=error.code,
                        char_count=len(text),
                        latency_ms=round(
                            (self._clock() - started) * 1000
                        ),
                    )
                    raise
                if ids:
                    self._record_sent_ids(ids)
                    self._record_exchange_ids(ids, direction="out")
                cursor = position
                self.state.advance_outbound(thread_id, cursor, item_id)
                progressed = True
                forwarded += 1
                self._log(
                    "outbound_forwarded",
                    item_id=item_id,
                    char_count=len(text),
                    chunks=len(ids),
                    status="sent",
                    latency_ms=round(
                        (self._clock() - started) * 1000
                    ),
                )
            if pending:
                break
            next_position = (
                data.get("nextPosition")
                if isinstance(data, dict)
                else None
            )
            has_more = (
                bool(data.get("hasMore"))
                if isinstance(data, dict)
                else False
            )
            if not has_more:
                break
            if cursor <= page_start_cursor:
                break
            if (
                isinstance(next_position, int)
                and not isinstance(next_position, bool)
                and next_position > cursor
            ):
                cursor = next_position
                self.state.advance_outbound(thread_id, cursor)
            if not progressed:
                break
        self.write_health(
            active_channel=self.state.active_channel(),
            outbound_seeded=True,
            outbound_cursor=self.state.outbound_cursor(thread_id),
        )
        return forwarded

    def run_outbound(self, stop_event: threading.Event) -> None:
        backoff = self.config.backoff_base
        last_log: float | None = None
        while not stop_event.is_set():
            try:
                forwarded = self.poll_outbound_once()
                now = self._clock()
                backoff = self.config.backoff_base
                cursor = self.state.outbound_cursor(
                    self.config.thread_id
                )
                self.write_health(
                    active_channel=self.state.active_channel(),
                    outbound_ok=True,
                    outbound_seeded=True,
                    outbound_cursor=cursor,
                    last_outbound_poll=now,
                )
                if (
                    last_log is None
                    or now - last_log >= self.config.status_log_interval
                ):
                    self._log(
                        "outbound_poll_ok",
                        cursor=cursor,
                        forwarded=forwarded,
                    )
                    last_log = now
            except MCPError as error:
                self.write_health(outbound_ok=False)
                self._log(
                    "outbound_poll_error",
                    kind="mcp",
                    status=error.status,
                    error=error.message[:160],
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            except TelegramError as error:
                self.write_health(outbound_ok=False)
                self._log(
                    "outbound_poll_error",
                    kind="telegram",
                    status_code=error.code,
                    error=(error.description or "")[:160],
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            except Exception as error:
                self.write_health(outbound_ok=False)
                self._log(
                    "outbound_poll_error",
                    kind="unexpected",
                    error=type(error).__name__,
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            self._sleep_or_stop(stop_event, self.config.poll_interval)

    def run_dashboard(self, stop_event: threading.Event) -> None:
        if not self.config.dashboard_enabled:
            return
        backoff = self.config.backoff_base
        last_log: float | None = None
        while not stop_event.is_set():
            try:
                action = self.sync_dashboard()
                now = self._clock()
                backoff = self.config.backoff_base
                if (
                    last_log is None
                    or action != "unchanged"
                    or now - last_log >= self.config.status_log_interval
                ):
                    health = self.read_health()
                    self._log(
                        "dashboard_poll_ok",
                        action=action,
                        item_count=health.get("dashboard_item_count", 0),
                    )
                    last_log = now
            except TelegramError as error:
                self.write_health(dashboard_ok=False)
                self._log(
                    "dashboard_poll_error",
                    kind="telegram",
                    status_code=error.code,
                    error=(error.description or "")[:160],
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            except Exception as error:
                self.write_health(dashboard_ok=False)
                self._log(
                    "dashboard_poll_error",
                    kind="unexpected",
                    error=type(error).__name__,
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            self._sleep_or_stop(
                stop_event, self.config.dashboard_interval
            )

    def run_attention_alerts(self, stop_event: threading.Event) -> None:
        if self.config.dashboard_enabled or not self.config.dashboard_alerts:
            return
        backoff = self.config.backoff_base
        last_log: float | None = None
        while not stop_event.is_set():
            try:
                action = self.sync_attention_alerts()
                now = self._clock()
                backoff = self.config.backoff_base
                if (
                    last_log is None
                    or action != "unchanged"
                    or now - last_log >= self.config.status_log_interval
                ):
                    self._log(
                        "attention_alert_poll_ok",
                        action=action,
                    )
                    last_log = now
            except TelegramError as error:
                self._log(
                    "attention_alert_poll_error",
                    kind="telegram",
                    status_code=error.code,
                    error=(error.description or "")[:160],
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            except Exception as error:
                self._log(
                    "attention_alert_poll_error",
                    kind="unexpected",
                    error=type(error).__name__,
                )
                self._sleep_or_stop(stop_event, backoff)
                backoff = min(backoff * 2, self.config.max_backoff)
                continue
            self._sleep_or_stop(
                stop_event, self.config.dashboard_interval
            )


def startup_telegram_checks(
    telegram: TelegramClient,
    *,
    stop_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[..., None] = log_event,
) -> dict[str, Any]:
    """Verify the bot token and that no Telegram webhook is configured."""

    def wait(delay: float) -> bool:
        if stop_event is not None:
            return stop_event.wait(delay)
        sleep_fn(delay)
        return False

    backoff = 2.0
    while True:
        if stop_event is not None and stop_event.is_set():
            return {}
        try:
            me = telegram.get_me()
            log_fn(
                "telegram_identity",
                bot_id=me.get("id"),
                username=me.get("username"),
            )
            break
        except TelegramError as error:
            log_fn(
                "startup_retry",
                step="getMe",
                status_code=error.code,
                error=(error.description or "")[:160],
            )
            if wait(backoff):
                return {}
            backoff = min(backoff * 2, 10.0)
    backoff = 2.0
    while True:
        if stop_event is not None and stop_event.is_set():
            return {}
        try:
            webhook = telegram.get_webhook_info()
            break
        except TelegramError as error:
            log_fn(
                "startup_retry",
                step="getWebhookInfo",
                status_code=error.code,
                error=(error.description or "")[:160],
            )
            if wait(backoff):
                return {}
            backoff = min(backoff * 2, 10.0)
    if webhook.get("url"):
        log_fn("fatal", reason="telegram_webhook_configured")
        raise RuntimeError(
            "Telegram webhook is configured; refuse to start getUpdates polling"
        )
    log_fn(
        "telegram_webhook_ok",
        url_present=False,
        pending_update_count=webhook.get("pending_update_count", 0),
    )
    return webhook


def register_bot_commands(
    telegram: TelegramClient,
    *,
    log_fn: Callable[..., None] = log_event,
) -> bool:
    """Best-effort BotFather command menu registration on startup."""
    commands = [dict(entry) for entry in BOT_COMMANDS]
    try:
        telegram.set_my_commands(commands)
    except Exception as error:
        log_fn(
            "telegram_commands_error",
            status_code=getattr(error, "code", None),
            error=(
                getattr(error, "description", "")
                or type(error).__name__
            )[:160],
        )
        return False
    log_fn(
        "telegram_commands_registered",
        commands=[entry["command"] for entry in commands],
        command_count=len(commands),
    )
    return True


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        config = BridgeConfig.from_env()
    except ValueError as error:
        log_event("config_error", error=str(error))
        return 2
    configure_redaction(config.telegram_token, config.mcp_token)
    state = StateStore(config.state_file)
    telegram = TelegramClient(
        config.telegram_token,
        config.telegram_api_base,
        owner_id=config.owner_id,
        max_attempts=config.max_attempts,
        backoff_base=config.backoff_base,
        max_backoff=config.max_backoff,
    )
    mcp = MCPClient(
        config.mcp_url,
        config.mcp_token,
        max_attempts=config.max_attempts,
        backoff_base=config.backoff_base,
        max_backoff=config.max_backoff,
    )
    bridge = Bridge(config, state, telegram, mcp)
    log_event(
        "startup",
        thread_id=config.thread_id,
        owner_configured=bool(config.owner_id),
        active_channel=state.active_channel(),
        state_file=str(config.state_file),
        health_file=str(config.health_file),
        poll_interval=config.poll_interval,
        long_poll_timeout=config.long_poll_timeout,
        dashboard_enabled=config.dashboard_enabled,
        dashboard_interval=config.dashboard_interval,
    )
    bridge.write_health(
        status="starting",
        active_channel=state.active_channel(),
        outbound_seeded=(
            state.outbound_cursor(config.thread_id) is not None
        ),
        outbound_cursor=state.outbound_cursor(config.thread_id),
        telegram_offset=state.telegram_offset(),
    )
    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        log_event("signal", signal=signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        checks = startup_telegram_checks(
            telegram, stop_event=stop_event, log_fn=log_event
        )
        if stop_event.is_set() and not checks:
            return 0
    except Exception as error:
        log_event("startup_error", error=type(error).__name__)
        if isinstance(error, RuntimeError) and "webhook" in str(error):
            return 1
        raise
    register_bot_commands(telegram, log_fn=log_event)
    if not config.dashboard_enabled:
        try:
            bridge.retire_dashboard_on_startup()
        except Exception as error:
            log_event(
                "dashboard_retire_error",
                error=type(error).__name__,
            )
    bridge.write_health(
        status="running",
        active_channel=state.active_channel(),
        outbound_seeded=(
            state.outbound_cursor(config.thread_id) is not None
        ),
        outbound_cursor=state.outbound_cursor(config.thread_id),
        telegram_offset=state.telegram_offset(),
        dashboard_enabled=config.dashboard_enabled,
        dashboard_message_id=state.dashboard_state().get("message_id"),
    )
    inbound = threading.Thread(
        target=bridge.run_inbound,
        args=(stop_event,),
        name="telegram-inbound",
        daemon=True,
    )
    outbound = threading.Thread(
        target=bridge.run_outbound,
        args=(stop_event,),
        name="t3-outbound",
        daemon=True,
    )
    dashboard = None
    if config.dashboard_enabled:
        dashboard = threading.Thread(
            target=bridge.run_dashboard,
            args=(stop_event,),
            name="attention-dashboard",
            daemon=True,
        )
    alerts = None
    if not config.dashboard_enabled and config.dashboard_alerts:
        alerts = threading.Thread(
            target=bridge.run_attention_alerts,
            args=(stop_event,),
            name="attention-alerts",
            daemon=True,
        )
    inbound.start()
    outbound.start()
    if dashboard is not None:
        dashboard.start()
    if alerts is not None:
        alerts.start()
    try:
        while not stop_event.wait(1.0):
            try:
                bridge.process_owner_card_outbox()
            except Exception as error:
                log_event(
                    "owner_card_outbox_error",
                    error=type(error).__name__,
                )
    finally:
        stop_event.set()
        inbound.join(timeout=5)
        outbound.join(timeout=5)
        if dashboard is not None:
            dashboard.join(timeout=5)
        if alerts is not None:
            alerts.join(timeout=5)
        state.save()
        log_event(
            "shutdown",
            telegram_offset=state.telegram_offset(),
            outbound_cursor=state.outbound_cursor(config.thread_id),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
