"""Pacing policy for streamed Telegram draft edits.

ZeroClaw's partial stream mode edits a Telegram message as model text arrives.
Telegram rate-limits edits per chat and can temporarily ban a bot that edits too
often, so the local proxy in ``telegram_stream_proxy.py`` applies this policy:
one edit per chat every ``min_interval_seconds``, at most ``max_edits`` interim
edits per message, and no interim edits while a 429 cooldown is active. Final
edits always pass: they carry the complete reply and must not be throttled or
capped.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping

DEFAULT_MIN_INTERVAL_SECONDS = 1.5
DEFAULT_MAX_EDITS = 20
DEFAULT_FINAL_RETRY_ATTEMPTS = 3
DEFAULT_FINAL_RETRY_LIMIT_SECONDS = 30.0
TRACKED_MESSAGE_LIMIT = 4096


class EditKind(str, Enum):
    """How one ``editMessageText`` body participates in streaming."""

    INTERIM = "interim"
    FINAL = "final"
    UI = "ui"


def classify_edit(body: Mapping, *, final_seen: bool = False) -> EditKind:
    """Classify an edit from the body ZeroClaw sends.

    ``reply_markup`` edits are model pickers or approval prompts, not drafts.
    A ``parse_mode`` edit is ZeroClaw's final HTML edit; the later plain retry
    after an HTML failure is still final because its message already saw a
    final edit.
    """

    if body.get("reply_markup") is not None:
        return EditKind.UI
    if body.get("parse_mode"):
        return EditKind.FINAL
    if final_seen:
        return EditKind.FINAL
    return EditKind.INTERIM


@dataclass(frozen=True)
class StreamingSettings:
    enabled: bool = True
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS
    max_edits: int = DEFAULT_MAX_EDITS
    final_retry_attempts: int = DEFAULT_FINAL_RETRY_ATTEMPTS
    final_retry_limit_seconds: float = DEFAULT_FINAL_RETRY_LIMIT_SECONDS

    @classmethod
    def from_mapping(cls, data: Mapping | None) -> "StreamingSettings":
        if not isinstance(data, Mapping):
            data = {}

        def number(name: str, default: float, minimum: float) -> float:
            try:
                value = float(data.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, value)

        def integer(name: str, default: int, minimum: int) -> int:
            try:
                value = int(data.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, value)

        enabled = data.get("enabled", True)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() not in {"0", "false", "no", "off"}
        else:
            enabled = bool(enabled)

        return cls(
            enabled=enabled,
            min_interval_seconds=number(
                "min_interval_seconds", DEFAULT_MIN_INTERVAL_SECONDS, 0.0
            ),
            max_edits=integer("max_edits", DEFAULT_MAX_EDITS, 0),
            final_retry_attempts=integer(
                "final_retry_attempts", DEFAULT_FINAL_RETRY_ATTEMPTS, 0
            ),
            final_retry_limit_seconds=number(
                "final_retry_limit_seconds", DEFAULT_FINAL_RETRY_LIMIT_SECONDS, 0.0
            ),
        )


def load_settings(path: Path) -> StreamingSettings:
    """Load the optional JSON config; a missing or invalid file means defaults."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return StreamingSettings()
    except (OSError, ValueError):
        return StreamingSettings()
    return StreamingSettings.from_mapping(data)


@dataclass(frozen=True)
class EditDecision:
    forward: bool
    reason: str
    wait_seconds: float = 0.0


@dataclass
class _MessageState:
    edits: int = 0
    last_attempt: float | None = None
    retry_at: float = 0.0
    final_seen: bool = False
    last_seen: float = 0.0


class StreamingEditController:
    """Thread-safe throttle, edit cap, and 429 cooldown state."""

    def __init__(
        self,
        settings: StreamingSettings | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings or StreamingSettings()
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[tuple[str, str], _MessageState] = {}
        self._chat_last_attempt: dict[str, float] = {}

    def final_seen(self, chat_id, message_id) -> bool:
        key = (str(chat_id), str(message_id))
        with self._lock:
            state = self._states.get(key)
            return bool(state and state.final_seen)

    def decide(
        self,
        chat_id,
        message_id,
        *,
        final: bool,
        now: float | None = None,
    ) -> EditDecision:
        now = self._clock() if now is None else now
        chat = str(chat_id)
        key = (chat, str(message_id))
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _MessageState()
                self._states[key] = state
            state.last_seen = now

            if not self.settings.enabled:
                if final:
                    state.final_seen = True
                return EditDecision(True, "disabled")

            if final:
                state.final_seen = True
                return EditDecision(True, "final", self._wait_for(state, now))

            if state.final_seen:
                return EditDecision(
                    True, "final-retry", self._wait_for(state, now)
                )

            if state.retry_at > now:
                return EditDecision(False, "rate-limited")
            if state.edits >= self.settings.max_edits:
                return EditDecision(False, "edit-cap")

            previous = self._chat_last_attempt.get(chat)
            if (
                previous is not None
                and now - previous < self.settings.min_interval_seconds
            ):
                return EditDecision(False, "throttle")

            state.edits += 1
            state.last_attempt = now
            self._chat_last_attempt[chat] = now
            self._prune()
            return EditDecision(True, "interim")

    def record_rate_limit(self, chat_id, message_id, retry_after: float) -> None:
        """Stop interim edits for this message until Telegram's cooldown ends."""

        now = self._clock()
        key = (str(chat_id), str(message_id))
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _MessageState()
                self._states[key] = state
            state.last_seen = now
            state.retry_at = max(state.retry_at, now + max(0.0, retry_after))

    def _wait_for(self, state: _MessageState, now: float) -> float:
        if state.retry_at <= now:
            return 0.0
        return min(
            state.retry_at - now, self.settings.final_retry_limit_seconds
        )

    def _prune(self) -> None:
        if len(self._states) <= TRACKED_MESSAGE_LIMIT:
            return
        ordered = sorted(self._states.items(), key=lambda item: item[1].last_seen)
        for key, _ in ordered[: len(self._states) - TRACKED_MESSAGE_LIMIT // 2]:
            del self._states[key]
        active_chats = {key[0] for key in self._states}
        for chat in list(self._chat_last_attempt):
            if chat not in active_chats:
                del self._chat_last_attempt[chat]
