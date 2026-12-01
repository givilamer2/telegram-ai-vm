#!/usr/bin/env python3
"""Keep the acknowledgement reaction on each inbound Telegram message.

ZeroClaw 0.9.0 adds one of a fixed pool of emoji to an incoming Telegram
message, then clears it when the turn completes. The pinned config accepts only
``ack_reactions`` (on/off); it has no reaction-retention or emoji setting.
This repo therefore disables ZeroClaw's acknowledgement reaction and applies
the same pool through Telegram's Bot API from the structured runtime trace.
Nothing clears the reaction afterwards.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import (  # noqa: E402
    CONFIG_DIR,
    SECRETS_FILE,
    log,
    secret,
)

# Mirrors TELEGRAM_ACK_REACTIONS in ZeroClaw 0.9.0.
ACK_EMOJI_POOL = ("⚡️", "👌", "👀", "🔥", "👍")
TELEGRAM_MESSAGE_ID = re.compile(r"^telegram_(-?\d+)_(\d+)$")
DEFAULT_API_BASE = "https://api.telegram.org"
DEFAULT_TRACE_FILE = Path(
    os.environ.get(
        "ASSISTANT_RUNTIME_TRACE",
        str(CONFIG_DIR / "data" / "state" / "runtime-trace.jsonl"),
    )
)
DEFAULT_POLL_SECONDS = 1.0
SEEN_LIMIT = 2048


def choose_emoji() -> str:
    return random.choice(ACK_EMOJI_POOL)


def reaction_target(event: dict) -> tuple[str, int] | None:
    """Return (chat_id, message_id) for an authorized inbound Telegram event."""
    descriptor = event.get("event")
    if not isinstance(descriptor, dict) or descriptor.get("action") != "inbound":
        return None
    attributes = event.get("attributes")
    if not isinstance(attributes, dict):
        return None
    if attributes.get("passive_context") is True:
        return None
    raw_message_id = attributes.get("message_id")
    if not isinstance(raw_message_id, str):
        return None
    match = TELEGRAM_MESSAGE_ID.fullmatch(raw_message_id)
    if match is None:
        return None
    chat_id, message_id = match.groups()
    return chat_id, int(message_id)


def reaction_body(chat_id: str, message_id: int, emoji: str) -> dict:
    return {
        "chat_id": chat_id,
        "message_id": message_id,
        "reaction": [{"type": "emoji", "emoji": emoji}],
    }


def post_reaction(
    bot_token: str,
    body: dict,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 15,
    retries: int = 2,
) -> None:
    url = f"{api_base.rstrip('/')}/bot{bot_token}/setMessageReaction"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8", "replace"))
            if not result.get("ok"):
                raise RuntimeError(f"Telegram rejected the reaction: {result}")
            return
        except urllib.error.HTTPError as error:
            details = error.read(300).decode("utf-8", "replace").strip()
            last_error = RuntimeError(
                f"Telegram setMessageReaction returned HTTP {error.code}: {details}"
            )
            if error.code < 500 and error.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            last_error = error
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Telegram setMessageReaction failed: {last_error}")


def handle_event(
    event: dict,
    *,
    bot_token: str,
    api_base: str = DEFAULT_API_BASE,
    emoji_picker=choose_emoji,
    sender=post_reaction,
) -> bool:
    target = reaction_target(event)
    if target is None:
        return False
    chat_id, message_id = target
    emoji = emoji_picker()
    sender(bot_token, reaction_body(chat_id, message_id, emoji), api_base=api_base)
    log(f"kept {emoji} on chat={chat_id} message={message_id}")
    return True


def follow_trace(
    path: Path,
    on_line,
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    skip_history: bool = True,
) -> None:
    """Tail the JSONL trace, including across rotation and truncation."""
    handle = None
    inode = None
    buffer = b""
    first_open = True

    def drain(current) -> bytes:
        nonlocal buffer
        buffer += current.read()
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if line.strip():
                on_line(line)
        return buffer

    while True:
        try:
            info = path.stat()
        except FileNotFoundError:
            if handle is not None:
                drain(handle)
                handle.close()
                handle = None
                inode = None
                buffer = b""
            time.sleep(poll_seconds)
            continue

        if handle is None or inode != info.st_ino:
            if handle is not None:
                drain(handle)
                handle.close()
                buffer = b""
            handle = path.open("rb")
            inode = info.st_ino
            if first_open and skip_history:
                handle.seek(0, os.SEEK_END)
            first_open = False
        elif handle.tell() > info.st_size:
            handle.seek(0)
            buffer = b""

        drain(handle)
        if len(buffer) > 1024 * 1024:
            # A single unterminated line should never grow without bound.
            buffer = b""
        time.sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trace", type=Path, default=DEFAULT_TRACE_FILE)
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--api-base", default=os.environ.get("TELEGRAM_API_BASE", DEFAULT_API_BASE))
    args = parser.parse_args(argv)

    bot_token = secret("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        log(f"TELEGRAM_BOT_TOKEN is not set in {SECRETS_FILE}")
        return 1

    seen: deque[str] = deque(maxlen=SEEN_LIMIT)
    seen_set: set[str] = set()

    def on_line(raw: bytes) -> None:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        target = reaction_target(event)
        if target is None:
            return
        key = f"{target[0]}:{target[1]}"
        if key in seen_set:
            return
        if len(seen) == seen.maxlen:
            seen_set.discard(seen[0])
        seen.append(key)
        seen_set.add(key)
        try:
            handle_event(event, bot_token=bot_token, api_base=args.api_base)
        except Exception as error:  # keep the watcher alive across API failures
            log(f"could not keep reaction for {key}: {error}")

    log(f"watching {args.trace} for inbound Telegram messages")
    try:
        follow_trace(args.trace, on_line, poll_seconds=max(0.2, args.poll_seconds))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
