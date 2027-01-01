#!/usr/bin/env python3
"""Deterministic bidirectional Telegram <-> T3 Code bridge sidecar.

The owner talks to the Chief of Staff thread through Telegram private DMs:

* Inbound: long-poll Telegram ``getUpdates``, accept only owner private DMs
  (strict chat/user allowlist), deduplicate by ``update_id``, and send text
  messages to T3 with ``t3_thread_send`` (``mode="auto"`` and a
  ``tg-<update_id>`` client request id).
* Outbound: poll the configured T3 thread with ``t3_thread_read`` and forward
  only completed local ``assistant_message`` items to Telegram.  Tool calls,
  reasoning, user messages, and subagent chatter are never mirrored.

State is persisted atomically in a single JSON file on the assistant state
volume.  On first start (or when the configured T3 thread changes) the
outbound cursor is seeded to the thread's current latest item so historical
Chief of Staff messages are never replayed into Telegram.

The process is stdlib-only apart from the optional ``telegramify-markdown``
package already installed in the assistant image for entity rendering.
Never log tokens, credentials, or message bodies.
"""

from __future__ import annotations

import copy
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import atomic_write_json, load_env_file  # noqa: E402

try:  # pragma: no cover - optional in local tests, installed in the image
    from telegramify_markdown import convert as markdown_to_telegram
except ImportError:  # pragma: no cover
    markdown_to_telegram = None


DEFAULT_STATE_FILE = (
    "/var/lib/telegram-assistant/agents/assistant/workspace/state/"
    "t3-chat-bridge.json"
)
DEFAULT_HEALTH_FILE = "/tmp/t3-chat-bridge-health.json"
DEFAULT_SECRETS_FILE = "/etc/telegram-assistant/secrets.env"
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"

TELEGRAM_MAX_UTF16 = 4096
TELEGRAM_LONG_POLL_TIMEOUT = 10
TELEGRAM_HTTP_TIMEOUT = 20
MCP_TIMEOUT = 25
POLL_INTERVAL = 2.0
STATUS_LOG_INTERVAL = 60.0
MAX_PAGE_ITEMS = 100
MAX_CHARS_PER_ITEM = 20000
MAX_SEEN_ITEM_IDS = 1000
MAX_ATTEMPTS = 3
BACKOFF_BASE = 1.0
MAX_BACKOFF = 10.0

MEDIA_NOTICE = (
    "I can only read text messages right now. "
    "Photos, files, and voice notes will be supported in phase 2."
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
        return cls(
            telegram_token=telegram_token,
            owner_id=owner_id,
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            thread_id=thread_id,
            state_file=Path(state_file),
            health_file=Path(health_file),
            telegram_api_base=get(
                "TELEGRAM_API_BASE", default=DEFAULT_TELEGRAM_API_BASE
            ),
            poll_interval=poll_interval,
            long_poll_timeout=long_poll_timeout,
            status_log_interval=status_log_interval,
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
        return data

    def _save_locked(self) -> None:
        atomic_write_json(self.path, self._data)

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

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
            self._data["outbound_thread_id"] = thread_id
            self._data["outbound_cursor"] = int(cursor)
            self._data["seen_item_ids"] = []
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


def split_telegram_message(
    text: str,
    entities: Iterable[dict[str, Any]] | None = None,
    limit: int = TELEGRAM_MAX_UTF16,
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Split rendered text and remap Telegram entity UTF-16 offsets per chunk."""
    entity_list = [dict(entity) for entity in (entities or [])]
    chunks: list[tuple[str, list[dict[str, Any]]]] = []
    for start, end, start_u16, end_u16 in _split_text_segments(text, limit):
        chunk_text = text[start:end]
        chunk_entities: list[dict[str, Any]] = []
        for entity in entity_list:
            offset = entity.get("offset")
            length = entity.get("length")
            if not isinstance(offset, int) or not isinstance(length, int):
                continue
            entity_start = offset
            entity_end = offset + length
            overlap_start = max(entity_start, start_u16)
            overlap_end = min(entity_end, end_u16)
            if overlap_end <= overlap_start:
                continue
            sliced = dict(entity)
            sliced["offset"] = overlap_start - start_u16
            sliced["length"] = overlap_end - overlap_start
            chunk_entities.append(sliced)
        chunks.append((chunk_text, chunk_entities))
    return chunks


def render_telegram_markdown(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Render Markdown to plain text + entities; fall back to raw text safely."""
    if markdown_to_telegram is None:
        return text, []
    try:
        rendered, entities = markdown_to_telegram(text)
    except Exception:
        return text, []
    if not isinstance(rendered, str):
        return text, []
    entity_dicts: list[dict[str, Any]] = []
    for entity in entities or []:
        if hasattr(entity, "to_dict"):
            raw = entity.to_dict()
        elif isinstance(entity, dict):
            raw = dict(entity)
        else:
            continue
        if isinstance(raw, dict):
            entity_dicts.append(raw)
    return rendered, entity_dicts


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
        self, method: str, payload: dict[str, Any], timeout: float | None = None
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

    def get_updates(
        self,
        *,
        offset: int,
        timeout: int = TELEGRAM_LONG_POLL_TIMEOUT,
        allowed_updates: tuple[str, ...] = ("message",),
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
    ) -> list[int]:
        chat = str(chat_id or self.owner_id)
        if not chat:
            raise ValueError("chat_id is required")
        rendered, entities = render_telegram_markdown(text or "")
        if not rendered:
            return []
        message_ids: list[int] = []
        for chunk_text, chunk_entities in split_telegram_message(
            rendered, entities
        ):
            result = self._send_chunk(
                chat, chunk_text, chunk_entities
            )
            if isinstance(result, dict) and isinstance(
                result.get("message_id"), int
            ):
                message_ids.append(result["message_id"])
        return message_ids

    def _send_chunk(
        self,
        chat: str,
        text: str,
        entities: list[dict[str, Any]],
    ) -> Any:
        plain = not entities
        attempts = 0
        while True:
            payload: dict[str, Any] = {
                "chat_id": chat,
                "text": text,
                "disable_web_page_preview": True,
            }
            if not plain:
                payload["entities"] = entities
            try:
                return self._call("sendMessage", payload)
            except TelegramError as error:
                if error.code == 400 and not plain:
                    plain = True
                    log_event(
                        "telegram_entities_fallback",
                        status_code=400,
                        char_count=len(text),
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


class Bridge:
    def __init__(
        self,
        config: BridgeConfig,
        state: StateStore,
        telegram: TelegramClient,
        mcp: MCPClient,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[..., None] = log_event,
    ):
        self.config = config
        self.state = state
        self.telegram = telegram
        self.mcp = mcp
        self._clock = clock
        self._sleep = sleep_fn
        self._log = log_fn
        self._health_lock = threading.Lock()
        self._health: dict[str, Any] = {
            "status": "starting",
            "outbound_seeded": (
                state.outbound_cursor(config.thread_id) is not None
            ),
            "outbound_cursor": state.outbound_cursor(config.thread_id),
            "telegram_offset": state.telegram_offset(),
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
            return self._forward_inbound_text(update_id, text)
        if self.has_media(message):
            return self._send_media_notice(update_id)
        self.state.set_telegram_offset(update_id + 1)
        self._log(
            "ignored_update",
            update_id=update_id,
            reason="unsupported_message",
        )
        return "ignored"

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
        self.state.set_telegram_offset(update_id + 1)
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
                outbound_seeded=True, outbound_cursor=existing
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
        self.state.seed_outbound(self.config.thread_id, cursor)
        self.write_health(
            outbound_seeded=True, outbound_cursor=cursor
        )
        self._log(
            "outbound_cursor_seeded",
            thread_id=self.config.thread_id,
            cursor=cursor,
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
                started = self._clock()
                text = self._read_full_item_text(item)
                if not text or not text.strip():
                    cursor = position
                    self.state.advance_outbound(
                        thread_id, cursor, item_id
                    )
                    progressed = True
                    continue
                try:
                    ids = self.telegram.send_message(
                        text, chat_id=self.config.owner_id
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
        state_file=str(config.state_file),
        health_file=str(config.health_file),
        poll_interval=config.poll_interval,
        long_poll_timeout=config.long_poll_timeout,
    )
    bridge.write_health(
        status="starting",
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
    bridge.write_health(
        status="running",
        outbound_seeded=(
            state.outbound_cursor(config.thread_id) is not None
        ),
        outbound_cursor=state.outbound_cursor(config.thread_id),
        telegram_offset=state.telegram_offset(),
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
    inbound.start()
    outbound.start()
    try:
        while not stop_event.wait(1.0):
            pass
    finally:
        stop_event.set()
        inbound.join(timeout=5)
        outbound.join(timeout=5)
        state.save()
        log_event(
            "shutdown",
            telegram_offset=state.telegram_offset(),
            outbound_cursor=state.outbound_cursor(config.thread_id),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
