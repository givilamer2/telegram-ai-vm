#!/usr/bin/env python3
"""Local Telegram Bot API filter that paces streamed draft edits.

ZeroClaw's ``stream_mode = "partial"`` sends the first draft immediately, then
calls ``editMessageText`` as model text arrives and finally edits the message
with the complete reply. This proxy sits between ZeroClaw and Telegram (via
``channels.telegram.home.api_base_url``) and applies one edit per chat every
1.5 seconds, caps interim edits, and stops editing after a 429. Final edits are
always forwarded unchanged, so the last visible text is the complete reply and
its HTML/markdown parse mode is preserved.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import CONFIG_DIR, log  # noqa: E402
from telegram_stream import (  # noqa: E402
    EditKind,
    StreamingEditController,
    StreamingSettings,
    classify_edit,
    load_settings,
)

DEFAULT_UPSTREAM = "https://api.telegram.org"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8082
DEFAULT_CONFIG = CONFIG_DIR / "telegram-stream.json"
MAX_REQUEST_BYTES = 52 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
UPSTREAM_TIMEOUT = 90
BOT_PATH = re.compile(r"^/bot[^/]+/[A-Za-z0-9_]+$")
FILE_PATH = re.compile(r"^/file/bot[^/]+/.+")
RETRY_AFTER = re.compile(r'"retry_after"\s*:\s*(\d+)')


def safe_path(path: str) -> str:
    """Hide the bot token before a path reaches the journal."""

    return re.sub(r"bot[^/]+", "bot<token>", path)


def retry_after_seconds(body: bytes) -> float | None:
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
        value = payload.get("parameters", {}).get("retry_after")
        if value is not None:
            return max(0.0, float(value))
    except (ValueError, AttributeError, TypeError):
        pass
    match = RETRY_AFTER.search(body.decode("utf-8", "replace"))
    if match is None:
        return None
    return float(match.group(1))


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "AssistantTelegramStream/1.0"
    upstream_base = DEFAULT_UPSTREAM
    settings = StreamingSettings()
    controller = StreamingEditController(settings)
    _noted: set[tuple[str, str, str]] = set()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._handle()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # BaseHTTPRequestHandler logs the request line, which contains the bot
        # token. Never write that to the journal.
        return

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/health":
            self._respond(200, b'{"ok":true}\n', "application/json")
            return
        is_file = bool(FILE_PATH.match(path))
        if not is_file and not BOT_PATH.match(path):
            self._respond(
                404,
                b'{"ok":false,"error_code":404,"description":"not found"}',
                "application/json",
            )
            return

        body = self._read_body()
        if body is None:
            return
        headers = self._client_headers()
        method_name = path.rsplit("/", 1)[-1]
        if (
            path.startswith("/bot")
            and method_name == "editMessageText"
            and body
        ):
            self._handle_edit(headers, body)
            return
        if is_file:
            self._forward_file(headers)
            return
        self._forward_json(method_name, headers, body)

    def _read_body(self) -> bytes | None:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                return self._read_chunked_body()
            return b""
        try:
            length = int(length_header)
        except ValueError:
            self._respond(
                400,
                b'{"ok":false,"error_code":400,"description":"bad content length"}',
                "application/json",
            )
            return None
        if length > MAX_REQUEST_BYTES:
            self._respond(
                413,
                b'{"ok":false,"error_code":413,"description":"request too large"}',
                "application/json",
            )
            return None
        if length <= 0:
            return b""
        body = self.rfile.read(length)
        if len(body) != length:
            self._respond(
                400,
                b'{"ok":false,"error_code":400,"description":"incomplete request"}',
                "application/json",
            )
            return None
        return body

    def _read_chunked_body(self) -> bytes | None:
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(128)
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                self._respond(
                    400,
                    b'{"ok":false,"error_code":400,"description":"bad chunk"}',
                    "application/json",
                )
                return None
            if size == 0:
                while self.rfile.readline(128) not in (b"\r\n", b"\n", b""):
                    pass
                return b"".join(chunks)
            total += size
            if total > MAX_REQUEST_BYTES:
                self._respond(
                    413,
                    b'{"ok":false,"error_code":413,"description":"request too large"}',
                    "application/json",
                )
                return None
            chunks.append(self.rfile.read(size))
            self.rfile.read(2)
        return b"".join(chunks)

    def _client_headers(self) -> dict[str, str]:
        skipped = {
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
            "keep-alive",
            "proxy-connection",
        }
        return {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in skipped
        }

    def _handle_edit(self, headers: dict[str, str], body: bytes) -> None:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._forward_json("editMessageText", headers, body)
            return
        if not isinstance(payload, dict):
            self._forward_json("editMessageText", headers, body)
            return
        chat_id = payload.get("chat_id")
        message_id = payload.get("message_id")
        if chat_id is None or message_id is None:
            self._forward_json("editMessageText", headers, body)
            return

        kind = classify_edit(
            payload,
            final_seen=self.controller.final_seen(chat_id, message_id),
        )
        if kind is EditKind.UI:
            self._forward_json("editMessageText", headers, body)
            return

        final = kind is EditKind.FINAL
        decision = self.controller.decide(
            chat_id, message_id, final=final
        )
        if not decision.forward:
            self._note_once(
                (str(chat_id), str(message_id), decision.reason),
                f"telegram stream: suppressed {decision.reason} edit "
                f"chat={chat_id} message={message_id}",
            )
            self._respond(200, b'{"ok":true,"result":true}', "application/json")
            return

        result = self._request_with_final_retries(
            headers,
            body,
            chat_id=chat_id,
            message_id=message_id,
            final=final,
            wait_seconds=decision.wait_seconds,
        )
        if result is None:
            return
        status, response_headers, response_body = result
        if status == 429:
            retry_after = retry_after_seconds(response_body)
            if retry_after is not None:
                self.controller.record_rate_limit(
                    chat_id, message_id, retry_after
                )
        self._send_json_response(status, response_headers, response_body)

    def _request_with_final_retries(
        self,
        headers: dict[str, str],
        body: bytes,
        *,
        chat_id,
        message_id,
        final: bool,
        wait_seconds: float,
    ):
        attempts = self.settings.final_retry_attempts if final else 0
        deadline = time.monotonic() + self.settings.final_retry_limit_seconds
        wait = wait_seconds if final else 0.0
        result = None
        for attempt in range(attempts + 1):
            if wait > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(wait, remaining))
            result = self._request_upstream(
                "POST", "editMessageText", headers, body
            )
            if result is None:
                return None
            status, _, response_body = result
            if status != 429 or not final or attempt >= attempts:
                return result
            retry_after = retry_after_seconds(response_body)
            if retry_after is None:
                return result
            self.controller.record_rate_limit(
                chat_id, message_id, retry_after
            )
            wait = retry_after
        return result

    def _forward_json(
        self, method_name: str, headers: dict[str, str], body: bytes
    ) -> None:
        result = self._request_upstream(
            self.command, method_name, headers, body
        )
        if result is None:
            return
        self._send_json_response(*result)

    def _forward_file(self, headers: dict[str, str]) -> None:
        request = self._request(headers)
        try:
            response = urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT)
        except urllib.error.HTTPError as error:
            self._send_json_response(error.code, error.headers, error.read())
            return
        except Exception as error:  # network failure, never log the URL
            log(
                f"telegram stream: upstream file request "
                f"{safe_path(self.path)} failed ({type(error).__name__})"
            )
            self._respond(
                502,
                b'{"ok":false,"error_code":502,"description":"upstream unavailable"}',
                "application/json",
            )
            return
        try:
            status = response.status
            content_type = response.headers.get(
                "Content-Type", "application/octet-stream"
            )
            length_header = response.headers.get("Content-Length")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if length_header is not None:
                self.send_header("Content-Length", length_header)
            else:
                self.close_connection = True
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                if length_header is not None:
                    remaining = int(length_header)
                    while remaining > 0:
                        chunk = response.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                else:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return
        finally:
            response.close()

    def _request_upstream(
        self,
        method: str,
        method_name: str,
        headers: dict[str, str],
        body: bytes,
    ):
        request = self._request(headers, body if method in {"POST", "PUT", "PATCH"} else None)
        try:
            response = urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT)
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()
        except Exception as error:  # network failure, never log the URL
            log(
                f"telegram stream: upstream {method_name} "
                f"{safe_path(self.path)} failed ({type(error).__name__})"
            )
            self._respond(
                502,
                b'{"ok":false,"error_code":502,"description":"upstream unavailable"}',
                "application/json",
            )
            return None
        try:
            content = response.read(MAX_RESPONSE_BYTES + 1)
        finally:
            response.close()
        if len(content) > MAX_RESPONSE_BYTES:
            self._respond(
                502,
                b'{"ok":false,"error_code":502,"description":"upstream response too large"}',
                "application/json",
            )
            return None
        return response.status, response.headers, content

    def _request(self, headers: dict[str, str], body: bytes | None = None):
        return urllib.request.Request(
            self.upstream_base + self.path,
            data=body,
            headers=headers,
            method=self.command,
        )

    def _send_json_response(self, status: int, headers, body: bytes) -> None:
        content_type = "application/json"
        if headers is not None:
            content_type = headers.get("Content-Type", content_type)
        self._respond(status, body, content_type)

    def _respond(
        self, status: int, body: bytes, content_type: str
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

    def _note_once(self, key: tuple[str, str, str], message: str) -> None:
        if key in self._noted:
            return
        if len(self._noted) > 4096:
            self._noted.clear()
        self._noted.add(key)
        log(message)


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    upstream: str = DEFAULT_UPSTREAM,
    settings: StreamingSettings | None = None,
    controller: StreamingEditController | None = None,
) -> ProxyServer:
    settings = settings or StreamingSettings()
    ProxyHandler.settings = settings
    ProxyHandler.controller = controller or StreamingEditController(settings)
    ProxyHandler.upstream_base = upstream.rstrip("/")
    return ProxyServer((host, port), ProxyHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help="bind address (loopback only)"
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--upstream",
        default=DEFAULT_UPSTREAM,
        help="Telegram Bot API base URL",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="JSON streaming settings",
    )
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    controller = StreamingEditController(settings)
    server = build_server(
        host=args.host,
        port=args.port,
        upstream=args.upstream,
        settings=settings,
        controller=controller,
    )
    log(
        "telegram stream filter listening on "
        f"{args.host}:{args.port} (enabled={settings.enabled}, "
        f"interval={settings.min_interval_seconds}s, "
        f"max_edits={settings.max_edits})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
