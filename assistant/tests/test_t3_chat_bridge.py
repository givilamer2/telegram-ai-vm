import contextlib
import html.parser
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import assistant_common  # noqa: E402
import attention  # noqa: E402
import t3_chat_bridge as bridge  # noqa: E402


OWNER_ID = "424242"
THREAD_ID = "mcp:launch:test-thread"
BOT_TOKEN = "bot-token-for-tests"
MCP_TOKEN = "mcp-token-for-tests"


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.html_sent = []
        self.edits = []
        self.pinned = []
        self.pin_attempts = []
        self.unpinned = []
        self.unpin_attempts = []
        self.commands = []
        self.set_commands_attempts = []
        self.get_my_commands_result = []
        self.unpin_error = None
        self.unpin_errors = {}
        self.set_commands_error = None
        self.delete_attempts = []
        self.deleted = []
        self.answered = []
        self.sent_reply_markups = []
        self.answer_error = None
        self.calls = []
        self._message_id = 0
        self.get_me_result = {
            "id": 1,
            "is_bot": True,
            "username": "test_bot",
        }
        self.webhook_info = {
            "url": "",
            "pending_update_count": 0,
        }
        self.send_error = None
        self.send_error_once = False
        self.html_send_error = None
        self.html_send_error_once = False
        self.edit_error = None
        self.edit_error_once = False
        self.pin_error = None
        self.delete_error = None
        self.delete_errors = {}
        self.updates = []
        self.files = {}
        self.file_bytes = {}
        self.get_file_error = None
        self.download_error = None

    def _next_message_id(self):
        self._message_id += 1
        return self._message_id

    def get_me(self):
        self.calls.append(("getMe",))
        return self.get_me_result

    def get_webhook_info(self):
        self.calls.append(("getWebhookInfo",))
        return self.webhook_info

    def get_updates(self, *, offset, timeout, allowed_updates=("message",)):
        self.calls.append(("getUpdates", offset, timeout))
        return list(self.updates)

    def get_file(self, file_id):
        self.calls.append(("getFile", file_id))
        if self.get_file_error is not None:
            raise self.get_file_error
        return dict(self.files[file_id])

    def download_file(self, file_path, *, max_bytes=bridge.TELEGRAM_MAX_FILE_BYTES):
        self.calls.append(("downloadFile", file_path, max_bytes))
        if self.download_error is not None:
            raise self.download_error
        data = self.file_bytes[file_path]
        if len(data) > max_bytes:
            raise bridge.MediaRejectedError(
                "too_large",
                "That file is too large. Telegram bots can only download "
                "files up to 20 MiB.",
            )
        if not data:
            raise bridge.MediaRejectedError(
                "empty",
                "That file appears to be empty, so I couldn't forward it.",
            )
        return data

    def send_message(
        self,
        text,
        *,
        chat_id=None,
        reply_markup=None,
        reply_markup_last=False,
    ):
        self.sent.append((str(chat_id), text))
        self.sent_reply_markups.append(
            {
                "reply_markup": reply_markup,
                "reply_markup_last": bool(reply_markup_last),
            }
        )
        self.calls.append(("sendMessage", str(chat_id), text))
        if self.send_error is not None:
            error = self.send_error
            if self.send_error_once:
                self.send_error = None
            raise error
        return [self._next_message_id()]

    def send_html_message(
        self,
        html_text,
        *,
        chat_id=None,
        disable_notification=False,
        disable_web_page_preview=True,
        reply_markup=None,
        status_out=None,
    ):
        self.calls.append(("sendHtmlMessage", str(chat_id), html_text))
        if self.html_send_error is not None:
            error = self.html_send_error
            if self.html_send_error_once:
                self.html_send_error = None
            raise error
        message_id = self._next_message_id()
        self.html_sent.append(
            {
                "chat_id": str(chat_id),
                "html": html_text,
                "disable_notification": bool(disable_notification),
                "disable_web_page_preview": bool(disable_web_page_preview),
                "reply_markup": reply_markup,
                "message_id": message_id,
            }
        )
        if status_out is not None:
            status_out["http_status"] = 200
            status_out["ok"] = True
        return [message_id]

    def edit_message(
        self,
        message_id,
        html_text,
        *,
        chat_id=None,
        disable_web_page_preview=True,
        reply_markup=None,
    ):
        self.calls.append(
            ("editMessageText", str(chat_id), message_id, html_text)
        )
        if self.edit_error is not None:
            error = self.edit_error
            if self.edit_error_once:
                self.edit_error = None
            raise error
        self.edits.append(
            {
                "chat_id": str(chat_id),
                "message_id": message_id,
                "html": html_text,
                "reply_markup": reply_markup,
            }
        )
        return {"message_id": message_id}

    def answer_callback_query(
        self, callback_query_id, text=None, *, show_alert=False
    ):
        self.calls.append(
            ("answerCallbackQuery", str(callback_query_id), text)
        )
        if self.answer_error is not None:
            error = self.answer_error
            raise error
        self.answered.append(
            {
                "callback_query_id": str(callback_query_id),
                "text": text,
                "show_alert": bool(show_alert),
            }
        )
        return True

    def delete_message(self, message_id, *, chat_id=None):
        self.calls.append(("deleteMessage", str(chat_id), message_id))
        self.delete_attempts.append(
            {"chat_id": str(chat_id), "message_id": message_id}
        )
        error = self.delete_errors.get(message_id, self.delete_error)
        if callable(error):
            error = error(message_id)
        if error is not None:
            raise error
        self.deleted.append(
            {"chat_id": str(chat_id), "message_id": message_id}
        )
        return True

    def pin_message(
        self,
        message_id,
        *,
        chat_id=None,
        disable_notification=True,
    ):
        self.calls.append(
            ("pinChatMessage", str(chat_id), message_id, disable_notification)
        )
        self.pin_attempts.append(
            {
                "chat_id": str(chat_id),
                "message_id": message_id,
                "disable_notification": bool(disable_notification),
            }
        )
        if self.pin_error is not None:
            raise self.pin_error
        self.pinned.append(
            {
                "chat_id": str(chat_id),
                "message_id": message_id,
                "disable_notification": bool(disable_notification),
            }
        )
        return True

    def unpin_chat_message(self, message_id, *, chat_id=None):
        self.calls.append(("unpinChatMessage", str(chat_id), message_id))
        self.unpin_attempts.append(
            {"chat_id": str(chat_id), "message_id": message_id}
        )
        error = self.unpin_errors.get(message_id, self.unpin_error)
        if callable(error):
            error = error(message_id)
        if error is not None:
            raise error
        self.unpinned.append(
            {"chat_id": str(chat_id), "message_id": message_id}
        )
        return True

    def set_my_commands(self, commands):
        normalized = [dict(entry) for entry in commands]
        self.calls.append(("setMyCommands", normalized))
        self.set_commands_attempts.append(normalized)
        if self.set_commands_error is not None:
            raise self.set_commands_error
        self.commands = normalized
        return True

    def get_my_commands(self):
        self.calls.append(("getMyCommands",))
        return [dict(entry) for entry in self.get_my_commands_result]


class FakeMCP:
    def __init__(self):
        self.calls = []
        self.uploads = []
        self.seed_items = []
        self.message_pages = []
        self.continuations = {}
        self.send_result = {
            "threadId": THREAD_ID,
            "messageId": "m-1",
            "runId": "r-1",
            "status": "running",
            "delivery": "started",
        }
        self.send_error = None
        self.prepare_result = None
        self.prepare_error = None
        self.upload_error = None
        self.send_attachments_result = {
            "threadId": THREAD_ID,
            "messageId": "m-att-1",
            "runId": "r-att-1",
            "status": "running",
        }
        self.send_attachments_error = None

    def prepare_attachment_upload(
        self, *, attachment_type, name, mime_type, size_bytes
    ):
        self.calls.append(
            (
                "t3_attachment_prepare_upload",
                {
                    "upload": {
                        "type": attachment_type,
                        "name": name,
                        "mimeType": mime_type,
                        "sizeBytes": size_bytes,
                    }
                },
            )
        )
        if self.prepare_error is not None:
            raise self.prepare_error
        if self.prepare_result is not None:
            return dict(self.prepare_result)
        return {
            "attachmentId": f"pending-{len(self.calls)}",
            "relativeUrl": f"/api/attachments/upload/tok-{len(self.calls)}",
            "uploadUrl": f"http://127.0.0.1:3773/api/attachments/upload/tok-{len(self.calls)}",
            "expiresAt": 9999999999999,
        }

    def upload_attachment_bytes(self, prepared, data, *, mime_type):
        self.uploads.append((dict(prepared), bytes(data), mime_type))
        if self.upload_error is not None:
            raise self.upload_error

    def send_thread_attachments(
        self, *, thread_id, message, attachments, client_request_id
    ):
        self.calls.append(
            (
                "t3_thread_send_attachments",
                {
                    "threadId": thread_id,
                    "clientRequestId": client_request_id,
                    "message": message,
                    "attachments": [dict(item) for item in attachments],
                },
            )
        )
        if self.send_attachments_error is not None:
            raise self.send_attachments_error
        return dict(self.send_attachments_result)

    def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "t3_thread_send":
            if self.send_error is not None:
                raise self.send_error
            return dict(self.send_result)
        if name != "t3_thread_read":
            raise AssertionError(f"unexpected tool {name}")
        if "itemId" in arguments:
            offset = arguments.get("textOffset", 0)
            queue = self.continuations.get(arguments["itemId"], [])
            if not queue:
                return {"items": [], "hasMore": False}
            return queue.pop(0)
        if arguments.get("view") == "activity":
            return {
                "thread": {"itemCount": len(self.seed_items)},
                "items": list(self.seed_items),
                "nextPosition": (
                    self.seed_items[-1]["position"]
                    if self.seed_items
                    else None
                ),
                "hasMore": False,
            }
        if arguments.get("view") == "messages":
            if not self.message_pages:
                return {
                    "items": [],
                    "nextPosition": arguments.get("afterPosition"),
                    "hasMore": False,
                }
            return self.message_pages.pop(0)
        raise AssertionError(f"unexpected read arguments {arguments}")


def owner_update(
    update_id,
    text,
    *,
    chat_type="private",
    user_id=OWNER_ID,
    date=None,
):
    message = {
        "message_id": update_id + 1,
        "from": {"id": int(user_id), "is_bot": False},
        "chat": {"id": int(user_id), "type": chat_type},
        "text": text,
    }
    if date is not None:
        message["date"] = date
    return {
        "update_id": update_id,
        "message": message,
    }


def callback_update(
    update_id,
    data,
    *,
    user_id=OWNER_ID,
    chat_id=None,
    chat_type="private",
    message_id=900,
):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": int(user_id), "is_bot": False},
            "message": {
                "message_id": message_id,
                "chat": {
                    "id": int(chat_id if chat_id is not None else user_id),
                    "type": chat_type,
                },
            },
            "data": data,
        },
    }


def assistant_item(
    position,
    text,
    *,
    item_id=None,
    status="completed",
    visibility="local",
    subagent_id=None,
    truncated=False,
    next_offset=None,
):
    return {
        "position": position,
        "itemId": item_id or f"item-{position}",
        "type": "assistant_message",
        "status": status,
        "visibility": visibility,
        "subagentId": subagent_id,
        "text": text,
        "textTruncated": truncated,
        "nextTextOffset": next_offset,
    }


class T3ChatBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "state" / "t3-chat-bridge.json"
        self.health_file = self.root / "health.json"
        self.logs = []
        self.telegram = FakeTelegram()
        self.mcp = FakeMCP()
        self.bridge = self.make_bridge()

    def make_bridge(self, *, thread_id=THREAD_ID, state=None):
        config = bridge.BridgeConfig(
            telegram_token=BOT_TOKEN,
            owner_id=OWNER_ID,
            mcp_url="http://127.0.0.1:3773/mcp",
            mcp_token=MCP_TOKEN,
            thread_id=thread_id,
            state_file=self.state_file,
            health_file=self.health_file,
            poll_interval=0.01,
            long_poll_timeout=0,
            max_attempts=2,
            backoff_base=0.0,
            max_backoff=0.0,
        )
        return bridge.Bridge(
            config,
            state or bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            sleep_fn=lambda _: None,
            log_fn=lambda event, **fields: self.logs.append(
                {"event": event, **fields}
            ),
        )

    def event_names(self):
        return [entry["event"] for entry in self.logs]

    def test_owner_allowlist_accepts_only_owner_private_dm(self):
        result = self.bridge.process_update(
            owner_update(100, "hello chief")
        )
        self.assertEqual(result, "forwarded")
        self.assertEqual(len(self.mcp.calls), 1)
        name, arguments = self.mcp.calls[0]
        self.assertEqual(name, "t3_thread_send")
        self.assertEqual(arguments["threadId"], THREAD_ID)
        self.assertEqual(arguments["message"], "hello chief")
        self.assertEqual(arguments["mode"], "auto")
        self.assertEqual(arguments["clientRequestId"], "tg-100")
        self.assertEqual(self.bridge.state.telegram_offset(), 101)

    def test_non_owner_group_and_bot_messages_are_ignored(self):
        updates = [
            owner_update(200, "private secret text", user_id="999999"),
            owner_update(
                201,
                "group secret text",
                chat_type="supergroup",
                user_id="-100123",
            ),
            {
                "update_id": 202,
                "message": {
                    "from": {
                        "id": int(OWNER_ID),
                        "is_bot": True,
                    },
                    "chat": {
                        "id": int(OWNER_ID),
                        "type": "private",
                    },
                    "text": "bot secret text",
                },
            },
            {
                "update_id": 203,
                "message": {
                    "from": {"id": int(OWNER_ID), "is_bot": False},
                    "chat": {"id": 777777, "type": "private"},
                    "text": "mismatch secret text",
                },
            },
        ]
        for update in updates:
            self.assertEqual(
                self.bridge.process_update(update), "ignored"
            )
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.telegram_offset(), 204)
        ignored = [
            entry
            for entry in self.logs
            if entry["event"] == "ignored_update"
        ]
        self.assertEqual(len(ignored), 4)
        self.assertEqual(ignored[0]["chat_id"], 999999)
        self.assertEqual(ignored[0]["chat_type"], "private")
        self.assertEqual(ignored[1]["chat_id"], -100123)
        self.assertEqual(ignored[1]["chat_type"], "supergroup")
        serialized = json.dumps(self.logs)
        for secret_text in (
            "private secret text",
            "group secret text",
            "bot secret text",
            "mismatch secret text",
        ):
            self.assertNotIn(secret_text, serialized)

    def test_update_id_dedup_persists_across_restart(self):
        update = owner_update(300, "once")
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        self.assertEqual(self.bridge.process_update(update), "duplicate")
        old_update = owner_update(299, "older")
        self.assertEqual(
            self.bridge.process_update(old_update), "duplicate"
        )
        self.assertEqual(
            [call[0] for call in self.mcp.calls], ["t3_thread_send"]
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 301)

        restarted_mcp = FakeMCP()
        self.mcp = restarted_mcp
        restarted = self.make_bridge()
        self.assertEqual(restarted.process_update(update), "duplicate")
        self.assertEqual(restarted_mcp.calls, [])
        self.assertEqual(restarted.state.telegram_offset(), 301)

    def test_inbound_transient_failure_keeps_update_for_idempotent_retry(self):
        self.mcp.send_error = bridge.MCPError(
            status=503, message="temporarily unavailable", transient=True
        )
        update = owner_update(700, "retry me")
        self.assertEqual(self.bridge.process_update(update), "retry")
        self.assertEqual(self.bridge.state.telegram_offset(), 0)
        self.mcp.send_error = None
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        self.assertEqual(self.bridge.state.telegram_offset(), 701)
        sends = [
            call
            for call in self.mcp.calls
            if call[0] == "t3_thread_send"
        ]
        self.assertEqual(len(sends), 2)
        self.assertEqual(
            sends[0][1]["clientRequestId"], "tg-700"
        )
        self.assertEqual(
            sends[1][1]["clientRequestId"], "tg-700"
        )

        self.mcp.send_error = bridge.MCPError(
            status=400, message="invalid thread", transient=False
        )
        self.assertEqual(
            self.bridge.process_update(owner_update(701, "bad request")),
            "error",
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 702)

    def test_first_start_seeds_cursor_and_never_replays_history(self):
        self.mcp.seed_items = [
            {"position": 42, "itemId": "checkpoint", "type": "checkpoint"}
        ]
        first = self.bridge.poll_outbound_once()
        self.assertEqual(first, 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.outbound_cursor(THREAD_ID), 42)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        seed_call = self.mcp.calls[0]
        self.assertEqual(seed_call[0], "t3_thread_read")
        self.assertEqual(seed_call[1]["view"], "activity")
        self.assertEqual(seed_call[1]["limit"], 1)
        poll_call = self.mcp.calls[1]
        self.assertEqual(poll_call[1]["view"], "messages")
        self.assertEqual(poll_call[1]["afterPosition"], 42)
        self.assertIn("outbound_cursor_seeded", self.event_names())

        # Default active_channel is "t3", so outbound replies stay silent.
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(43, "silent reply on t3", item_id="silent-1")
                ],
                "nextPosition": 43,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.outbound_cursor(THREAD_ID), 43)
        self.assertTrue(self.bridge.state.is_seen("silent-1"))

        # Once the owner chats in Telegram, subsequent replies mirror.
        self.assertEqual(
            self.bridge.process_update(owner_update(101, "ping from tg")),
            "forwarded",
        )
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(44, "new reply after tg", item_id="new-1")
                ],
                "nextPosition": 44,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent, [(OWNER_ID, "new reply after tg")]
        )
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 44
        )
        # A second poll of the same cursor must not duplicate.
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(len(self.telegram.sent), 1)

    def test_thread_repoint_reseeds_cursor_without_replay(self):
        self.mcp.seed_items = [
            {"position": 10, "itemId": "seed-old", "type": "checkpoint"}
        ]
        self.bridge.poll_outbound_once()
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 10
        )

        new_mcp = FakeMCP()
        new_mcp.seed_items = [
            {"position": 77, "itemId": "seed-new", "type": "checkpoint"}
        ]
        self.mcp = new_mcp
        repointed = self.make_bridge(thread_id="mcp:launch:new-thread")
        self.assertEqual(repointed.poll_outbound_once(), 0)
        self.assertEqual(
            repointed.state.outbound_cursor("mcp:launch:new-thread"), 77
        )
        self.assertEqual(new_mcp.calls[0][1]["threadId"], "mcp:launch:new-thread")
        self.assertEqual(new_mcp.calls[0][1]["view"], "activity")

    def test_split_long_text_on_boundaries_and_utf16_limit(self):
        text = ("a" * 3000) + "\n" + ("b" * 3000)
        chunks = bridge.split_text(text, 4096)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0], ("a" * 3000) + "\n")
        self.assertEqual(chunks[1], "b" * 3000)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(bridge.utf16_len(chunk) <= 4096 for chunk in chunks))

        long_words = " ".join(f"word{i}" for i in range(1200))
        word_chunks = bridge.split_text(long_words, 4096)
        self.assertGreater(len(word_chunks), 1)
        self.assertEqual("".join(word_chunks), long_words)
        for chunk in word_chunks[:-1]:
            self.assertLessEqual(bridge.utf16_len(chunk), 4096)
            self.assertTrue(chunk.endswith(" "))
        self.assertLessEqual(
            bridge.utf16_len(word_chunks[-1]), 4096
        )

        emoji_text = "😀" * 3000  # 6000 UTF-16 code units
        emoji_chunks = bridge.split_text(emoji_text, 4096)
        self.assertEqual("".join(emoji_chunks), emoji_text)
        for chunk in emoji_chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 4096)
            self.assertEqual(chunk, "😀" * (bridge.utf16_len(chunk) // 2))

    def test_telegram_send_html_chunks_and_falls_back_on_parse_error(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=2,
            backoff_base=0,
        )
        payloads = []
        parse_failure = {"done": False}

        def fake_call(method, payload, timeout=None):
            payloads.append((method, dict(payload)))
            if (
                payload.get("parse_mode") == "HTML"
                and not parse_failure["done"]
            ):
                parse_failure["done"] = True
                raise bridge.TelegramError(
                    "sendMessage",
                    code=400,
                    description="Bad Request: can't parse entities: Unsupported start tag",
                )
            return {"message_id": len(payloads)}

        client._call = fake_call
        text = "**Header** & <tag>\n\n" + ("\n".join(f"line {i}" for i in range(700)))
        ids = client.send_message(text)
        self.assertGreater(len(ids), 1)
        self.assertEqual(len(payloads), len(ids) + 1)
        first_method, first_payload = payloads[0]
        retry_method, retry_payload = payloads[1]
        self.assertEqual(first_method, "sendMessage")
        self.assertEqual(retry_method, "sendMessage")
        self.assertEqual(first_payload.get("parse_mode"), "HTML")
        self.assertTrue(first_payload.get("disable_web_page_preview"))
        self.assertIn("<b>Header</b> &amp; &lt;tag&gt;", first_payload["text"])
        self.assertNotIn("parse_mode", retry_payload)
        self.assertTrue(retry_payload.get("disable_web_page_preview"))
        self.assertIn("Header & <tag>", retry_payload["text"])
        self.assertNotIn("<b>", retry_payload["text"])
        # Subsequent chunks still attempt HTML mode.
        self.assertEqual(payloads[2][1].get("parse_mode"), "HTML")
        for _, payload in payloads:
            self.assertLessEqual(
                bridge.utf16_len(payload["text"]), 4096
            )
            self.assertEqual(payload["chat_id"], OWNER_ID)
            self.assertTrue(payload["disable_web_page_preview"])

    def test_telegram_no_fallback_on_non_parse_400_429_or_500(self):
        for code, desc in (
            (400, "Bad Request: chat not found"),
            (400, "Bad Request: message text is empty"),
            (429, "Too Many Requests"),
            (500, "Internal Server Error"),
        ):
            with self.subTest(code=code, desc=desc):
                client = bridge.TelegramClient(
                    BOT_TOKEN,
                    owner_id=OWNER_ID,
                    sleep_fn=lambda _: None,
                    max_attempts=1,
                    backoff_base=0,
                )
                calls = []

                def fake_call(method, payload, timeout=None):
                    calls.append(dict(payload))
                    raise bridge.TelegramError(
                        method, code=code, description=desc
                    )

                client._call = fake_call
                with self.assertRaises(bridge.TelegramError) as ctx:
                    client.send_message("**hello**")
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].get("parse_mode"), "HTML")
                self.assertTrue(calls[0].get("disable_web_page_preview"))

    def test_telegram_retries_transient_429_and_5xx_bounded(self):
        sleeps = []
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            max_attempts=3,
            backoff_base=1.0,
            max_backoff=10.0,
            sleep_fn=sleeps.append,
        )
        responses = [
            bridge.TelegramError(
                "sendMessage", code=429, retry_after=2.0
            ),
            bridge.TelegramError(
                "sendMessage", code=502, description="bad gateway"
            ),
            {"message_id": 9},
        ]

        def fake_call(method, payload, timeout=None):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        client._call = fake_call
        self.assertEqual(client.send_message("hello"), [9])
        self.assertEqual(sleeps, [2.0, 2.0])
        self.assertEqual(responses, [])

        sleeps.clear()
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            max_attempts=2,
            backoff_base=1.0,
            max_backoff=10.0,
            sleep_fn=sleeps.append,
        )
        calls = []

        def always_fail(method, payload, timeout=None):
            calls.append(method)
            raise bridge.TelegramError(
                "sendMessage", code=500, description="server error"
            )

        client._call = always_fail
        with self.assertRaises(bridge.TelegramError):
            client.send_message("hello")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_outbound_skips_non_assistant_and_waits_for_running(self):
        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.bridge.state.set_active_channel("telegram")
        self.mcp.message_pages.extend(
            [
                {
                    "items": [
                        {
                            "position": 11,
                            "itemId": "u-11",
                            "type": "user_message",
                            "createdBy": "agent",
                            "creationSource": "mcp",
                            "status": "completed",
                            "text": "owner text",
                        },
                        {
                            "position": 12,
                            "itemId": "r-12",
                            "type": "reasoning",
                            "status": "completed",
                            "text": "internal reasoning",
                        },
                        {
                            "position": 13,
                            "itemId": "t-13",
                            "type": "dynamic_tool",
                            "status": "completed",
                            "text": "tool payload",
                        },
                        assistant_item(
                            14,
                            "subagent message",
                            item_id="sub-14",
                            subagent_id="subagent-1",
                        ),
                        assistant_item(15, "visible reply", item_id="a-15"),
                        assistant_item(
                            16,
                            "partial reply",
                            item_id="a-16",
                            status="running",
                        ),
                    ],
                    "nextPosition": 16,
                    "hasMore": False,
                },
                {
                    "items": [
                        assistant_item(
                            16, "completed reply", item_id="a-16"
                        )
                    ],
                    "nextPosition": 16,
                    "hasMore": False,
                },
            ]
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent, [(OWNER_ID, "visible reply")]
        )
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 15
        )
        self.assertFalse(
            self.bridge.state.is_seen("a-16")
        )

        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, "visible reply"), (OWNER_ID, "completed reply")],
        )
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 16
        )
        self.assertTrue(self.bridge.state.is_seen("a-15"))
        self.assertTrue(self.bridge.state.is_seen("a-16"))
        serialized = json.dumps(self.logs)
        for hidden in (
            "owner text",
            "internal reasoning",
            "tool payload",
            "subagent message",
            "partial reply",
        ):
            self.assertNotIn(hidden, serialized)

    def test_outbound_reassembles_truncated_text(self):
        self.bridge.state.seed_outbound(THREAD_ID, 20)
        self.bridge.state.set_active_channel("telegram")
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(
                        21,
                        "part-one-",
                        item_id="long-1",
                        truncated=True,
                        next_offset=9,
                    )
                ],
                "nextPosition": 21,
                "hasMore": False,
            }
        )
        self.mcp.continuations["long-1"] = [
            {
                "items": [
                    assistant_item(
                        21,
                        "part-two-",
                        item_id="long-1",
                        truncated=True,
                        next_offset=18,
                    )
                ]
            },
            {
                "items": [
                    assistant_item(
                        21,
                        "part-three",
                        item_id="long-1",
                        truncated=False,
                    )
                ]
            },
        ]
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, "part-one-part-two-part-three")],
        )
        self.assertEqual(
            [
                call[1].get("textOffset")
                for call in self.mcp.calls
                if call[0] == "t3_thread_read"
                and "itemId" in call[1]
            ],
            [9, 18],
        )

    def test_media_notice_for_owner_and_ignore_others(self):
        owner_unsupported = {
            "update_id": 400,
            "message": {
                "from": {"id": int(OWNER_ID), "is_bot": False},
                "chat": {"id": int(OWNER_ID), "type": "private"},
                "sticker": {"file_id": "sticker-file"},
            },
        }
        self.assertEqual(
            self.bridge.process_update(owner_unsupported), "media_notice"
        )
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, bridge.MEDIA_NOTICE)],
        )
        self.assertIn("photos", bridge.MEDIA_NOTICE)
        self.assertIn("documents/files", bridge.MEDIA_NOTICE)
        self.assertIn("voice notes", bridge.MEDIA_NOTICE)
        self.assertIn("audio", bridge.MEDIA_NOTICE)
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.telegram_offset(), 401)

        owner_location = {
            "update_id": 401,
            "message": {
                "from": {"id": int(OWNER_ID), "is_bot": False},
                "chat": {"id": int(OWNER_ID), "type": "private"},
                "location": {"latitude": 59.9, "longitude": 10.7},
            },
        }
        self.assertEqual(
            self.bridge.process_update(owner_location), "media_notice"
        )
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertEqual(self.bridge.state.telegram_offset(), 402)

        for offset_id, payload in enumerate(
            (
                {"photo": [{"file_id": "photo-file"}]},
                {"document": {"file_id": "doc-file", "file_name": "a.pdf"}},
                {"voice": {"file_id": "voice-file"}},
                {"audio": {"file_id": "audio-file"}},
            ),
            start=402,
        ):
            other_media = {
                "update_id": offset_id,
                "message": {
                    "from": {"id": 999, "is_bot": False},
                    "chat": {"id": 999, "type": "private"},
                    **payload,
                },
            }
            self.assertEqual(
                self.bridge.process_update(other_media), "ignored"
            )
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.telegram_offset(), 406)

    def test_state_persistence_is_atomic_and_reloads(self):
        store = bridge.StateStore(self.state_file)
        store.set_telegram_offset(500)
        store.seed_outbound(THREAD_ID, 20)
        store.advance_outbound(THREAD_ID, 21, "item-21")
        store.advance_outbound(THREAD_ID, 22, "item-22")
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(raw["telegram_offset"], 500)
        self.assertEqual(raw["outbound_thread_id"], THREAD_ID)
        self.assertEqual(raw["outbound_cursor"], 22)
        self.assertEqual(raw["seen_item_ids"], ["item-21", "item-22"])
        self.assertEqual(raw["active_channel"], "t3")
        self.assertEqual(raw["bridge_message_ids"], [])
        self.assertEqual(raw["bridge_run_ids"], [])
        self.assertEqual(
            os.stat(self.state_file).st_mode & 0o777, 0o600
        )
        self.assertEqual(
            list(self.state_file.parent.iterdir()), [self.state_file]
        )

        reloaded = bridge.StateStore(self.state_file)
        self.assertEqual(reloaded.telegram_offset(), 500)
        self.assertEqual(reloaded.outbound_cursor(THREAD_ID), 22)
        self.assertTrue(reloaded.is_seen("item-22"))

        original = self.state_file.read_bytes()
        with mock.patch.object(
            assistant_common.os,
            "replace",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(OSError):
                store.set_telegram_offset(999)
        self.assertEqual(self.state_file.read_bytes(), original)
        self.assertEqual(
            list(self.state_file.parent.iterdir()), [self.state_file]
        )

    def test_health_file_contains_only_safe_status(self):
        self.bridge.write_health(
            outbound_seeded=True,
            outbound_cursor=55,
            telegram_offset=12,
        )
        health = json.loads(
            self.health_file.read_text(encoding="utf-8")
        )
        self.assertTrue(health["outbound_seeded"])
        self.assertEqual(health["active_channel"], "t3")
        self.assertEqual(health["outbound_cursor"], 55)
        self.assertEqual(health["telegram_offset"], 12)
        serialized = json.dumps(health)
        self.assertNotIn(BOT_TOKEN, serialized)
        self.assertNotIn(MCP_TOKEN, serialized)

    def test_startup_checks_verify_identity_and_reject_webhook(self):
        logs = []
        webhook = bridge.startup_telegram_checks(
            self.telegram,
            log_fn=lambda event, **fields: logs.append(
                {"event": event, **fields}
            ),
        )
        self.assertEqual(webhook["url"], "")
        self.assertEqual(
            [entry["event"] for entry in logs],
            ["telegram_identity", "telegram_webhook_ok"],
        )

        self.telegram.webhook_info = {
            "url": "https://example.invalid/webhook",
            "pending_update_count": 1,
        }
        with self.assertRaises(RuntimeError):
            bridge.startup_telegram_checks(
                self.telegram, log_fn=lambda *_, **__: None
            )

    def test_logs_redact_tokens(self):
        bridge.configure_redaction(BOT_TOKEN, MCP_TOKEN)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            bridge.log_event(
                "probe",
                error=f"leaked {BOT_TOKEN} and {MCP_TOKEN}",
            )
        line = output.getvalue().strip()
        self.assertNotIn(BOT_TOKEN, line)
        self.assertNotIn(MCP_TOKEN, line)
        self.assertIn("[redacted]", line)


class _FakeHTTPResponse:
    def __init__(self, body, *, status=200, headers=None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n=-1):
        return self._buf.read(n)

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class InboundMediaTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "state" / "t3-chat-bridge.json"
        self.health_file = self.root / "health.json"
        self.logs = []
        self.telegram = FakeTelegram()
        self.mcp = FakeMCP()
        self.config = bridge.BridgeConfig(
            telegram_token=BOT_TOKEN,
            owner_id=OWNER_ID,
            mcp_url="http://100.86.181.21:3773/mcp",
            mcp_token=MCP_TOKEN,
            thread_id=THREAD_ID,
            state_file=self.state_file,
            health_file=self.health_file,
            poll_interval=0.01,
            long_poll_timeout=0,
            max_attempts=2,
            backoff_base=0.0,
            max_backoff=0.0,
        )
        self.bridge = bridge.Bridge(
            self.config,
            bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            sleep_fn=lambda _: None,
            log_fn=lambda event, **fields: self.logs.append(
                {"event": event, **fields}
            ),
        )

    def _owner_media_update(self, update_id, **fields):
        return {
            "update_id": update_id,
            "message": {
                "message_id": update_id + 1,
                "from": {"id": int(OWNER_ID), "is_bot": False},
                "chat": {"id": int(OWNER_ID), "type": "private"},
                **fields,
            },
        }

    def test_inbound_photo_picks_highest_res_and_forwards_with_caption(self):
        photo_bytes = b"\xff\xd8\xff\xe0fake-jpeg-data"
        self.telegram.files["hi-res"] = {
            "file_id": "hi-res",
            "file_path": "photos/file_42.jpg",
            "file_size": len(photo_bytes),
        }
        self.telegram.file_bytes["photos/file_42.jpg"] = photo_bytes
        update = self._owner_media_update(
            800,
            photo=[
                {"file_id": "thumb", "width": 90, "height": 90, "file_size": 500},
                {"file_id": "hi-res", "width": 1280, "height": 960, "file_size": 1000},
            ],
            caption="  look at this sensitive caption  ",
        )
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        self.assertEqual(self.bridge.state.telegram_offset(), 801)
        self.assertEqual(
            self.telegram.calls,
            [
                ("getFile", "hi-res"),
                ("downloadFile", "photos/file_42.jpg", bridge.TELEGRAM_MAX_FILE_BYTES),
            ],
        )
        self.assertEqual(len(self.mcp.uploads), 1)
        _, uploaded_bytes, uploaded_mime = self.mcp.uploads[0]
        self.assertEqual(uploaded_bytes, photo_bytes)
        self.assertEqual(uploaded_mime, "image/jpeg")

        prepare_name, prepare_args = self.mcp.calls[0]
        self.assertEqual(prepare_name, "t3_attachment_prepare_upload")
        self.assertEqual(
            prepare_args,
            {
                "upload": {
                    "type": "image",
                    "name": "telegram-photo-800.jpg",
                    "mimeType": "image/jpeg",
                    "sizeBytes": len(photo_bytes),
                }
            },
        )
        send_name, send_args = self.mcp.calls[1]
        self.assertEqual(send_name, "t3_thread_send_attachments")
        self.assertEqual(send_args["threadId"], THREAD_ID)
        self.assertEqual(send_args["clientRequestId"], "tg-800")
        self.assertEqual(send_args["message"], "look at this sensitive caption")
        self.assertEqual(
            send_args["attachments"],
            [
                {
                    "type": "image",
                    "id": "pending-1",
                    "name": "telegram-photo-800.jpg",
                    "mimeType": "image/jpeg",
                    "sizeBytes": len(photo_bytes),
                }
            ],
        )
        serialized = json.dumps(self.logs)
        self.assertNotIn("sensitive caption", serialized)
        self.assertNotIn("fake-jpeg-data", serialized)
        self.assertNotIn("uploadUrl", serialized)
        self.assertEqual(self.logs[-1]["event"], "inbound_media_forwarded")
        self.assertEqual(self.logs[-1]["media_kind"], "photo")
        self.assertEqual(self.logs[-1]["mime_type"], "image/jpeg")
        self.assertEqual(self.logs[-1]["size_bytes"], len(photo_bytes))

    def test_inbound_photo_without_caption_uses_default_and_png_path(self):
        png_bytes = b"\x89PNG\r\n\x1a\npng-payload"
        self.telegram.files["p1"] = {
            "file_id": "p1",
            "file_path": "photos/shot.png",
            "file_size": len(png_bytes),
        }
        self.telegram.file_bytes["photos/shot.png"] = png_bytes
        update = self._owner_media_update(
            801,
            photo=[{"file_id": "p1", "width": 640, "height": 480}],
        )
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        prepare_args = self.mcp.calls[0][1]["upload"]
        self.assertEqual(prepare_args["type"], "image")
        self.assertEqual(prepare_args["name"], "telegram-photo-801.png")
        self.assertEqual(prepare_args["mimeType"], "image/png")
        send_args = self.mcp.calls[1][1]
        self.assertEqual(send_args["message"], "[Photo sent from Telegram]")

    def test_inbound_documents_image_vs_file_and_oversized_image_downgrade(self):
        cases = [
            ("doc-png", "screen.png", "image/png", b"png-bytes", "image", "image/png", "screen.png"),
            ("doc-webp", "pic.webp", "image/webp", b"webp-bytes", "image", "image/webp", "pic.webp"),
            ("doc-pdf", "../dir/report.pdf", "application/pdf", b"%PDF-1.7", "file", "application/pdf", "report.pdf"),
            ("doc-heic", "photo.heic", "image/heic", b"heic-bytes", "file", "image/heic", "photo.heic"),
            ("doc-missing", None, None, b"raw-bytes", "file", "application/octet-stream", "file-814"),
        ]
        for idx, (fid, fname, mime, payload, expected_type, expected_mime, expected_name) in enumerate(cases, start=810):
            self.mcp.calls.clear()
            self.mcp.uploads.clear()
            self.telegram.files[fid] = {
                "file_id": fid,
                "file_path": f"documents/{fid}",
                "file_size": len(payload),
            }
            self.telegram.file_bytes[f"documents/{fid}"] = payload
            doc = {"file_id": fid, "file_size": len(payload)}
            if fname is not None:
                doc["file_name"] = fname
            if mime is not None:
                doc["mime_type"] = mime
            self.assertEqual(
                self.bridge.process_update(self._owner_media_update(idx, document=doc)),
                "forwarded",
            )
            upload_spec = self.mcp.calls[0][1]["upload"]
            self.assertEqual(upload_spec["type"], expected_type)
            self.assertEqual(upload_spec["mimeType"], expected_mime)
            self.assertEqual(upload_spec["name"], expected_name)
            self.assertEqual(
                self.mcp.calls[1][1]["message"],
                f"[File sent from Telegram: {expected_name}]",
            )

        # 12 MiB PNG exceeds T3's 10 MiB image limit -> downgrade to type="file"
        self.mcp.calls.clear()
        self.mcp.uploads.clear()
        big_png = b"x" * (12 * 1024 * 1024)
        self.telegram.files["doc-big-png"] = {
            "file_id": "doc-big-png",
            "file_path": "documents/big.png",
            "file_size": len(big_png),
        }
        self.telegram.file_bytes["documents/big.png"] = big_png
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    820,
                    document={
                        "file_id": "doc-big-png",
                        "file_name": "big.png",
                        "mime_type": "image/png",
                        "file_size": len(big_png),
                    },
                )
            ),
            "forwarded",
        )
        self.assertEqual(self.mcp.calls[0][1]["upload"]["type"], "file")
        self.assertEqual(self.mcp.calls[1][1]["attachments"][0]["type"], "file")

    def test_inbound_voice_and_audio_with_and_without_caption(self):
        ogg_bytes = b"OggS-voice"
        self.telegram.files["v1"] = {
            "file_id": "v1",
            "file_path": "voice/file_1.oga",
            "file_size": len(ogg_bytes),
        }
        self.telegram.file_bytes["voice/file_1.oga"] = ogg_bytes
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    830,
                    voice={"file_id": "v1", "duration": 7, "mime_type": "audio/ogg"},
                )
            ),
            "forwarded",
        )
        self.assertEqual(self.mcp.calls[0][1]["upload"]["type"], "file")
        self.assertEqual(self.mcp.calls[0][1]["upload"]["mimeType"], "audio/ogg")
        self.assertEqual(self.mcp.calls[0][1]["upload"]["name"], "voice-830.ogg")
        self.assertEqual(
            self.mcp.calls[1][1]["message"], "[Voice note sent from Telegram]"
        )
        self.assertEqual(self.logs[-1]["duration_s"], 7)

        self.mcp.calls.clear()
        mp3_bytes = b"ID3-audio"
        self.telegram.files["a1"] = {
            "file_id": "a1",
            "file_path": "music/clip.mp3",
            "file_size": len(mp3_bytes),
        }
        self.telegram.file_bytes["music/clip.mp3"] = mp3_bytes
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    831,
                    audio={"file_id": "a1", "duration": 15, "file_name": "clip.mp3"},
                    caption="listen to this",
                )
            ),
            "forwarded",
        )
        self.assertEqual(self.mcp.calls[0][1]["upload"]["type"], "file")
        self.assertEqual(self.mcp.calls[0][1]["upload"]["mimeType"], "audio/mpeg")
        self.assertEqual(self.mcp.calls[0][1]["upload"]["name"], "clip.mp3")
        self.assertEqual(self.mcp.calls[1][1]["message"], "listen to this")

        self.mcp.calls.clear()
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    832,
                    audio={"file_id": "a1", "mime_type": "audio/mpeg"},
                )
            ),
            "forwarded",
        )
        self.assertEqual(self.mcp.calls[0][1]["upload"]["name"], "audio-832.mp3")
        self.assertEqual(
            self.mcp.calls[1][1]["message"], "[Audio sent from Telegram]"
        )

    def test_resolve_upload_url_prefers_relative_url_over_loopback(self):
        mcp_url = "http://100.86.181.21:3773/mcp"
        self.assertEqual(
            bridge.resolve_upload_url(
                mcp_url,
                {
                    "relativeUrl": "/api/attachments/upload/abc.sig",
                    "uploadUrl": "http://127.0.0.1:3773/api/attachments/upload/abc.sig",
                },
            ),
            "http://100.86.181.21:3773/api/attachments/upload/abc.sig",
        )
        self.assertEqual(
            bridge.resolve_upload_url(
                mcp_url,
                {"relativeUrl": "/api/attachments/upload/abc.sig"},
            ),
            "http://100.86.181.21:3773/api/attachments/upload/abc.sig",
        )
        self.assertEqual(
            bridge.resolve_upload_url(
                mcp_url,
                {"uploadUrl": "https://uploads.example.test/api/attachments/upload/abc"},
            ),
            "https://uploads.example.test/api/attachments/upload/abc",
        )
        with self.assertRaises(bridge.MCPError):
            bridge.resolve_upload_url(mcp_url, {"relativeUrl": "//evil.test/x"})

    def test_mcp_upload_attachment_bytes_posts_raw_bytes_without_auth_and_retries(self):
        client = bridge.MCPClient(
            "http://100.86.181.21:3773/mcp",
            MCP_TOKEN,
            max_attempts=2,
            backoff_base=0.0,
            sleep_fn=lambda _: None,
        )
        captured = []
        calls = {"count": 0}

        def fake_urlopen(request, timeout=None):
            captured.append(
                (
                    request.full_url,
                    request.get_method(),
                    dict(request.header_items()),
                    request.data,
                )
            )
            calls["count"] += 1
            if calls["count"] == 1:
                raise bridge.urllib.error.HTTPError(
                    request.full_url,
                    503,
                    "Service Unavailable",
                    {},
                    io.BytesIO(b"busy"),
                )
            return _FakeHTTPResponse(b"", status=204)

        with mock.patch.object(bridge.urllib.request, "urlopen", side_effect=fake_urlopen):
            client.upload_attachment_bytes(
                {
                    "relativeUrl": "/api/attachments/upload/signed-tok",
                    "uploadUrl": "http://127.0.0.1:3773/api/attachments/upload/signed-tok",
                },
                b"hello",
                mime_type="text/plain",
            )
        self.assertEqual(len(captured), 2)
        url, method, headers, body = captured[0]
        self.assertEqual(
            url, "http://100.86.181.21:3773/api/attachments/upload/signed-tok"
        )
        self.assertEqual(method, "POST")
        self.assertEqual(body, b"hello")
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered["content-type"], "text/plain")
        self.assertEqual(lowered["content-length"], "5")
        self.assertNotIn("authorization", lowered)

    def test_size_guards_reject_pre_download_getfile_and_streaming_overlimit(self):
        # 1) Pre-download file_size > 20 MiB never calls getFile or downloadFile
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    840,
                    document={
                        "file_id": "too-big",
                        "file_name": "huge.zip",
                        "mime_type": "application/zip",
                        "file_size": bridge.TELEGRAM_MAX_FILE_BYTES + 1,
                    },
                )
            ),
            "media_rejected",
        )
        self.assertEqual(self.telegram.calls, [("sendMessage", OWNER_ID, mock.ANY)])
        self.assertIn("20 MiB", self.telegram.sent[-1][1])
        self.assertEqual(self.bridge.state.telegram_offset(), 841)
        self.assertEqual(self.logs[-1]["event"], "inbound_media_rejected")

        # 2) Telegram getFile returns HTTP 400 "file is too big"
        self.telegram.calls.clear()
        self.telegram.get_file_error = bridge.TelegramError(
            "getFile", code=400, description="Bad Request: file is too big"
        )
        self.assertEqual(
            self.bridge.process_update(
                self._owner_media_update(
                    841,
                    document={"file_id": "big-server", "file_name": "x.bin"},
                )
            ),
            "media_rejected",
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 842)
        self.telegram.get_file_error = None

        # 3) Real download_file enforces Content-Length header before reading
        tg = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            max_attempts=1,
            sleep_fn=lambda _: None,
        )
        with mock.patch.object(
            bridge.urllib.request,
            "urlopen",
            return_value=_FakeHTTPResponse(
                b"abc", headers={"Content-Length": "100"}
            ),
        ):
            with self.assertRaises(bridge.MediaRejectedError) as ctx:
                tg.download_file("docs/a.bin", max_bytes=10)
            self.assertEqual(ctx.exception.reason, "too_large")

        # 4) Real download_file aborts streaming when Content-Length is missing
        read_sizes = []

        class _EndlessStream:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n):
                read_sizes.append(n)
                return b"a" * n

        with mock.patch.object(
            bridge.urllib.request, "urlopen", return_value=_EndlessStream()
        ):
            with self.assertRaises(bridge.MediaRejectedError) as ctx:
                tg.download_file("docs/stream.bin", max_bytes=1024)
            self.assertEqual(ctx.exception.reason, "too_large")
        self.assertEqual(read_sizes, [1025])

        # 5) Empty 0-byte download raises MediaRejectedError("empty")
        with mock.patch.object(
            bridge.urllib.request,
            "urlopen",
            return_value=_FakeHTTPResponse(b"", headers={"Content-Length": "0"}),
        ):
            with self.assertRaises(bridge.MediaRejectedError) as ctx:
                tg.download_file("docs/empty.bin", max_bytes=1024)
            self.assertEqual(ctx.exception.reason, "empty")

        # 6) Path traversal rejected before network request
        with self.assertRaises(bridge.TelegramError):
            tg.download_file("../secret/token")

    def test_transient_media_failures_do_not_advance_offset_and_retry(self):
        data = b"photo-bytes"
        self.telegram.files["p-retry"] = {
            "file_id": "p-retry",
            "file_path": "photos/retry.jpg",
            "file_size": len(data),
        }
        self.telegram.file_bytes["photos/retry.jpg"] = data
        update = self._owner_media_update(
            850,
            photo=[{"file_id": "p-retry", "width": 100, "height": 100}],
        )

        # Transient getFile error
        self.telegram.get_file_error = bridge.TelegramError("getFile", code=502)
        self.assertEqual(self.bridge.process_update(update), "retry")
        self.assertEqual(self.bridge.state.telegram_offset(), 0)
        self.telegram.get_file_error = None

        # Transient upload error
        self.mcp.upload_error = bridge.MCPError(
            status=503, message="storage busy", transient=True
        )
        self.assertEqual(self.bridge.process_update(update), "retry")
        self.assertEqual(self.bridge.state.telegram_offset(), 0)
        self.mcp.upload_error = None

        # Transient send_thread_attachments error
        self.mcp.send_attachments_error = bridge.MCPError(
            status=500, message="server error", transient=True
        )
        self.assertEqual(self.bridge.process_update(update), "retry")
        self.assertEqual(self.bridge.state.telegram_offset(), 0)
        self.mcp.send_attachments_error = None

        # Next attempt succeeds with idempotent clientRequestId
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        self.assertEqual(self.bridge.state.telegram_offset(), 851)
        sends = [
            args
            for name, args in self.mcp.calls
            if name == "t3_thread_send_attachments"
        ]
        self.assertEqual([s["clientRequestId"] for s in sends], ["tg-850", "tg-850"])

    def test_download_error_and_media_logs_redact_tokens_and_captions(self):
        tg = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            max_attempts=1,
            sleep_fn=lambda _: None,
        )
        secret_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/photos/secret.jpg"
        with mock.patch.object(
            bridge.urllib.request,
            "urlopen",
            side_effect=bridge.urllib.error.URLError(f"boom {secret_url}"),
        ):
            with self.assertRaises(bridge.TelegramError) as ctx:
                tg.download_file("photos/secret.jpg")
        self.assertNotIn(BOT_TOKEN, ctx.exception.description)
        self.assertNotIn("photos/secret.jpg", ctx.exception.description)

        with mock.patch.object(
            bridge.urllib.request,
            "urlopen",
            side_effect=bridge.urllib.error.HTTPError(
                secret_url, 404, f"Not Found {secret_url}", {}, io.BytesIO(b"nope")
            ),
        ):
            with self.assertRaises(bridge.TelegramError) as ctx:
                tg.download_file("photos/secret.jpg")
        self.assertEqual(ctx.exception.code, 404)
        self.assertNotIn(BOT_TOKEN, ctx.exception.description)
        self.assertNotIn("photos/secret.jpg", ctx.exception.description)

        self.telegram.files["p-sec"] = {
            "file_id": "p-sec",
            "file_path": "photos/secret.jpg",
            "file_size": 4,
        }
        self.telegram.file_bytes["photos/secret.jpg"] = b"1234"
        self.mcp.upload_error = bridge.MCPError(
            status=500,
            message=f"failed with {BOT_TOKEN} and {MCP_TOKEN}",
            transient=True,
        )
        output = io.StringIO()
        real_log_bridge = bridge.Bridge(
            self.config,
            bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            sleep_fn=lambda _: None,
            log_fn=bridge.log_event,
        )
        with contextlib.redirect_stdout(output):
            real_log_bridge.process_update(
                self._owner_media_update(
                    860,
                    photo=[{"file_id": "p-sec", "width": 10, "height": 10}],
                    caption="super-private-caption",
                )
            )
        logged = output.getvalue()
        self.assertNotIn(BOT_TOKEN, logged)
        self.assertNotIn(MCP_TOKEN, logged)
        self.assertNotIn("super-private-caption", logged)
        self.assertNotIn("photos/secret.jpg", logged)


class _TagBalanceChecker(html.parser.HTMLParser):
    ALLOWED = {"b", "i", "code", "pre", "a", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.ALLOWED:
            self.errors.append(f"disallowed tag <{tag}>")
        if tag == "a":
            hrefs = [v for k, v in attrs if k == "href"]
            if not hrefs or not hrefs[0].lower().startswith(("http://", "https://")):
                self.errors.append(f"unsafe href {hrefs!r}")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"mismatched </{tag}> (stack={self.stack})")
            return
        self.stack.pop()


def _assert_balanced_telegram_html(testcase, chunk):
    checker = _TagBalanceChecker()
    checker.feed(chunk)
    checker.close()
    testcase.assertEqual(checker.errors, [], f"HTML errors in {chunk!r}")
    testcase.assertEqual(checker.stack, [], f"Unclosed tags in {chunk!r}")


class TelegramHtmlFormattingTests(unittest.TestCase):
    def test_escaping_outside_and_inside_code(self):
        md = "Compare a < b && c > d and `x < y & z > 0`."
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertEqual(
            rendered,
            "Compare a &lt; b &amp;&amp; c &gt; d and <code>x &lt; y &amp; z &gt; 0</code>.",
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_bold_italic_and_snake_case_preserved(self):
        md = (
            "Use **bold**, *italic*, _also italic_, ***both***, __strong__, "
            "and keep parse_mode, t3_chat_bridge, disable_web_page_preview, "
            "foo_bar_baz intact (_note_)."
        )
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertEqual(
            rendered,
            "Use <b>bold</b>, <i>italic</i>, <i>also italic</i>, "
            "<b><i>both</i></b>, <b>strong</b>, and keep parse_mode, "
            "t3_chat_bridge, disable_web_page_preview, foo_bar_baz intact "
            "(<i>note</i>).",
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_nested_emphasis_and_math_stars(self):
        self.assertEqual(
            bridge.markdown_to_telegram_html("**bold and *italic***"),
            "<b>bold and <i>italic</i></b>",
        )
        self.assertEqual(
            bridge.markdown_to_telegram_html("*italic and **bold***"),
            "<i>italic and <b>bold</b></i>",
        )
        self.assertEqual(
            bridge.markdown_to_telegram_html("2 * 3 * 4"),
            "2 * 3 * 4",
        )

    def test_inline_and_fenced_code_suppress_markdown(self):
        md = (
            "Inline `**not bold** _not italic_ [link](https://x.com) <tag>` "
            "and `` with `tick` ``.\n\n"
            "```python\n"
            "# Not a heading\n"
            "**not bold** _not italic_\n"
            'if a < b and c > d: print("x & y")\n'
            "t3-thread://keep-literal-in-code\n"
            "```"
        )
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertIn(
            "<code>**not bold** _not italic_ [link](https://x.com) &lt;tag&gt;</code>",
            rendered,
        )
        self.assertIn("<code>with `tick`</code>", rendered)
        self.assertIn(
            "<pre><code># Not a heading\n"
            "**not bold** _not italic_\n"
            'if a &lt; b and c &gt; d: print("x &amp; y")\n'
            "t3-thread://keep-literal-in-code</code></pre>",
            rendered,
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_unclosed_fence_still_escaped_and_closed(self):
        md = "```sh\necho <ok> & **raw**"
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertEqual(
            rendered,
            "<pre><code>echo &lt;ok&gt; &amp; **raw**</code></pre>",
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_headings_lists_and_blockquotes(self):
        md = (
            "# Title\n"
            "\n\n\n"
            "Intro line.\n"
            "## **Section** [Chief](t3-thread://abc)\n"
            "- one\n"
            "* two\n"
            "+ three\n"
            "  - nested\n"
            "*italic start*\n"
            "> note with a < b\n"
        )
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertEqual(
            rendered,
            "<b>Title</b>\n\n"
            "Intro line.\n\n"
            "<b>Section Chief</b>\n"
            "• one\n"
            "• two\n"
            "• three\n"
            "  • nested\n"
            "<i>italic start</i>\n"
            "<blockquote>note with a &lt; b</blockquote>",
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_http_links_escape_href_and_handle_parens(self):
        md = (
            '[A & B](https://example.com/search?q="hi"&p=1) '
            "[Wiki](https://en.wikipedia.org/wiki/Foo_(bar)) "
            '[Titled](http://example.com "title")'
        )
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertEqual(
            rendered,
            '<a href="https://example.com/search?q=&quot;hi&quot;&amp;p=1">A &amp; B</a> '
            '<a href="https://en.wikipedia.org/wiki/Foo_(bar)">Wiki</a> '
            '<a href="http://example.com">Titled</a>',
        )
        _assert_balanced_telegram_html(self, rendered)

    def test_t3_thread_and_non_http_links_never_leak_schemes(self):
        md = (
            "Ping [Chief of Staff](t3-thread://mcp:launch:abc123) and "
            "[**Ops**](t3-thread://xyz) or [](t3-thread://empty).\n"
            "Bare ref t3-thread://deadbeef. And (t3-thread://parenthesized).\n"
            "See [hosts](file:///etc/hosts) and [mail](mailto:a@b.test) "
            "and [bad](javascript:alert(1))."
        )
        rendered = bridge.markdown_to_telegram_html(md)
        self.assertNotIn("t3-thread://", rendered)
        self.assertNotIn("file://", rendered)
        self.assertNotIn("mailto:", rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertNotIn("href=", rendered)
        self.assertIn("<b>Chief of Staff</b>", rendered)
        self.assertIn("<b>Ops</b>", rendered)
        self.assertIn("<b>hosts</b>", rendered)
        self.assertIn("<b>mail</b>", rendered)
        self.assertIn("<b>bad</b>", rendered)
        self.assertIn("Bare ref.", rendered)
        _assert_balanced_telegram_html(self, rendered)

    def test_send_message_sets_html_parse_mode_and_disables_preview(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=1,
        )
        captured = []
        client._call = lambda method, payload, timeout=None: (
            captured.append((method, dict(payload))) or {"message_id": 7}
        )
        ids = client.send_message(
            "Check [docs](https://example.com) and [Chief](t3-thread://id1)"
        )
        self.assertEqual(ids, [7])
        self.assertEqual(len(captured), 1)
        method, payload = captured[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertTrue(payload["disable_web_page_preview"])
        self.assertEqual(
            payload["text"],
            'Check <a href="https://example.com">docs</a> and <b>Chief</b>',
        )

    def test_empty_after_stripping_t3_thread_url_sends_nothing(self):
        client = bridge.TelegramClient(
            BOT_TOKEN, owner_id=OWNER_ID, max_attempts=1
        )
        client._call = mock.Mock(side_effect=AssertionError("should not call"))
        self.assertEqual(client.send_message("t3-thread://only-link"), [])
        self.assertEqual(client.send_message("[](t3-thread://only-link)"), [])

    def test_chunking_prefers_paragraphs_and_keeps_inline_tags_whole(self):
        p1 = "First paragraph. " * 20
        p2 = "Second paragraph with <b>important bold phrase</b>. " * 15
        p3 = "Third paragraph."
        html_text = f"{p1}\n\n{p2}\n\n{p3}"
        chunks = bridge.split_telegram_html(html_text, limit=600)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 600)
            _assert_balanced_telegram_html(self, chunk)
        self.assertTrue(chunks[0].startswith("First paragraph."))
        self.assertIn("Third paragraph.", chunks[-1])

    def test_chunking_never_splits_inline_tag_when_top_level_break_exists(self):
        prefix = "a " * 40
        tagged = "<b>" + ("important" * 2) + "</b>"
        suffix = " " + ("z " * 40)
        html_text = prefix + tagged + suffix
        chunks = bridge.split_telegram_html(html_text, limit=95)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 95)
            _assert_balanced_telegram_html(self, chunk)
        self.assertTrue(any(tagged in chunk for chunk in chunks))

    def test_chunking_balances_oversized_pre_code_block(self):
        lines = [f"row_{i:03d}: x < y & z > {i}" for i in range(250)]
        md = "```python\n" + "\n".join(lines) + "\n```"
        rendered = bridge.markdown_to_telegram_html(md)
        chunks = bridge.split_telegram_html(rendered, limit=1200)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 1200)
            self.assertTrue(chunk.startswith("<pre><code>"))
            self.assertTrue(chunk.endswith("</code></pre>"))
            _assert_balanced_telegram_html(self, chunk)
        recovered = "\n".join(
            chunk[len("<pre><code>") : -len("</code></pre>")]
            for chunk in chunks
        )
        self.assertEqual(
            recovered,
            rendered[len("<pre><code>") : -len("</code></pre>")],
        )

    def test_chunking_never_splits_entities_or_surrogates(self):
        md = "```txt\n" + ("a<b&c>d" * 1000) + "\n```"
        rendered = bridge.markdown_to_telegram_html(md)
        chunks = bridge.split_telegram_html(rendered, limit=4000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 4000)
            self.assertLessEqual(len(chunk), 4096)
            _assert_balanced_telegram_html(self, chunk)
        # Reassembling strips per-chunk wrappers cleanly with intact entities.
        joined = "".join(
            chunk[len("<pre><code>") : -len("</code></pre>")]
            for chunk in chunks
        )
        self.assertEqual(
            joined,
            rendered[len("<pre><code>") : -len("</code></pre>")],
        )

        emoji_html = "<b>" + ("😀" * 2500) + "</b>"
        emoji_chunks = bridge.split_telegram_html(emoji_html, limit=4000)
        self.assertGreater(len(emoji_chunks), 1)
        for chunk in emoji_chunks:
            self.assertLessEqual(bridge.utf16_len(chunk), 4000)
            _assert_balanced_telegram_html(self, chunk)


class ActiveChannelGatingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "state" / "t3-chat-bridge.json"
        self.health_file = self.root / "health.json"
        self.logs = []
        self.telegram = FakeTelegram()
        self.mcp = FakeMCP()
        self.config = bridge.BridgeConfig(
            telegram_token=BOT_TOKEN,
            owner_id=OWNER_ID,
            mcp_url="http://127.0.0.1:3773/mcp",
            mcp_token=MCP_TOKEN,
            thread_id=THREAD_ID,
            state_file=self.state_file,
            health_file=self.health_file,
            poll_interval=0.01,
            long_poll_timeout=0,
            max_attempts=2,
            backoff_base=0.0,
            max_backoff=0.0,
        )
        self.bridge = self.make_bridge()

    def make_bridge(self, *, thread_id=THREAD_ID, state=None):
        config = bridge.BridgeConfig(
            telegram_token=BOT_TOKEN,
            owner_id=OWNER_ID,
            mcp_url="http://127.0.0.1:3773/mcp",
            mcp_token=MCP_TOKEN,
            thread_id=thread_id,
            state_file=self.state_file,
            health_file=self.health_file,
            poll_interval=0.01,
            long_poll_timeout=0,
            max_attempts=2,
            backoff_base=0.0,
            max_backoff=0.0,
        )
        return bridge.Bridge(
            config,
            state or bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            sleep_fn=lambda _: None,
            log_fn=lambda event, **fields: self.logs.append(
                {"event": event, **fields}
            ),
        )

    @staticmethod
    def user_item(
        position,
        text,
        *,
        item_id=None,
        message_id=None,
        run_id=None,
        created_by="user",
        creation_source="web",
        sender_thread_id=None,
        visibility="local",
        client_request_id=None,
    ):
        item = {
            "position": position,
            "itemId": item_id or f"u-item-{position}",
            "type": "user_message",
            "status": "completed",
            "visibility": visibility,
            "text": text,
        }
        if message_id is not None:
            item["messageId"] = message_id
        if run_id is not None:
            item["runId"] = run_id
        if created_by is not None:
            item["createdBy"] = created_by
        if creation_source is not None:
            item["creationSource"] = creation_source
        if sender_thread_id is not None:
            item["senderThreadId"] = sender_thread_id
        if client_request_id is not None:
            item["clientRequestId"] = client_request_id
        return item

    def test_default_and_legacy_upgrade_state_is_t3_silent(self):
        # Fresh start defaults to "t3" and suppresses replies.
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(
                        11, "secret reply body", item_id="a-11"
                    )
                ],
                "nextPosition": 11,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.outbound_cursor(THREAD_ID), 11)
        self.assertTrue(self.bridge.state.is_seen("a-11"))
        suppressed = [
            e for e in self.logs if e["event"] == "outbound_suppressed"
        ]
        self.assertEqual(len(suppressed), 1)
        self.assertEqual(suppressed[0]["reason"], "active_channel_t3")
        self.assertEqual(suppressed[0]["active_channel"], "t3")
        self.assertEqual(suppressed[0]["item_id"], "a-11")
        self.assertEqual(suppressed[0]["position"], 11)
        self.assertNotIn("secret reply body", json.dumps(self.logs))

        # Legacy v1 state file without active_channel / bridge_*_ids upgrades to "t3".
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "telegram_offset": 77,
                    "outbound_thread_id": THREAD_ID,
                    "outbound_cursor": 20,
                    "seen_item_ids": ["old-1"],
                }
            ),
            encoding="utf-8",
        )
        upgraded = bridge.StateStore(self.state_file)
        self.assertEqual(upgraded.active_channel(), "t3")
        self.assertEqual(upgraded.telegram_offset(), 77)
        self.assertEqual(upgraded.outbound_cursor(THREAD_ID), 20)
        self.assertTrue(upgraded.is_seen("old-1"))
        self.assertFalse(upgraded.is_bridge_originated({"messageId": "m-1"}))

        upgraded_bridge = self.make_bridge(state=upgraded)
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(21, "still silent after upgrade", item_id="a-21")
                ],
                "nextPosition": 21,
                "hasMore": False,
            }
        )
        self.assertEqual(upgraded_bridge.poll_outbound_once(), 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(upgraded.outbound_cursor(THREAD_ID), 21)

    def test_owner_chats_in_t3_ui_stays_silent(self):
        self.bridge.state.seed_outbound(THREAD_ID, 1)
        self.mcp.message_pages.append(
            {
                "items": [
                    self.user_item(2, "hello from web", creation_source="web"),
                    assistant_item(3, "reply in web", item_id="a-3"),
                    self.user_item(4, "hello from mobile", creation_source="mobile"),
                    assistant_item(5, "reply in mobile", item_id="a-5"),
                ],
                "nextPosition": 5,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.bridge.state.outbound_cursor(THREAD_ID), 5)

    def test_telegram_text_flips_channel_persists_and_mirrors_followups(self):
        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.mcp.send_result = {
            "threadId": THREAD_ID,
            "messageId": "m-tg-1",
            "runId": "r-tg-1",
            "status": "running",
            "delivery": "started",
        }
        self.assertEqual(
            self.bridge.process_update(owner_update(900, "hi from telegram")),
            "forwarded",
        )
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        health = json.loads(self.health_file.read_text(encoding="utf-8"))
        self.assertEqual(health["active_channel"], "telegram")
        changed = [
            e for e in self.logs if e["event"] == "active_channel_changed"
        ]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["from_channel"], "t3")
        self.assertEqual(changed[0]["to_channel"], "telegram")
        self.assertEqual(changed[0]["message_id"], "m-tg-1")
        self.assertEqual(changed[0]["run_id"], "r-tg-1")
        self.assertNotIn("hi from telegram", json.dumps(self.logs))

        # Reloading from disk preserves active_channel and bridge ids.
        reloaded = self.make_bridge()
        self.assertEqual(reloaded.state.active_channel(), "telegram")
        self.assertTrue(
            reloaded.state.is_bridge_originated({"messageId": "m-tg-1"})
        )
        self.assertTrue(
            reloaded.state.is_bridge_originated({"runId": "r-tg-1"})
        )

        # Chief of Staff reply AND follow-up update both mirror to Telegram.
        self.mcp.message_pages.extend(
            [
                {
                    "items": [
                        assistant_item(11, "first reply", item_id="a-11")
                    ],
                    "nextPosition": 11,
                    "hasMore": False,
                },
                {
                    "items": [
                        assistant_item(12, "follow-up reply", item_id="a-12")
                    ],
                    "nextPosition": 12,
                    "hasMore": False,
                },
            ]
        )
        self.assertEqual(reloaded.poll_outbound_once(), 1)
        self.assertEqual(reloaded.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, "first reply"), (OWNER_ID, "follow-up reply")],
        )

    def test_telegram_media_flips_channel_and_records_ids(self):
        self.bridge.state.seed_outbound(THREAD_ID, 20)
        photo_bytes = b"\xff\xd8\xff\xe0photo"
        self.telegram.files["pic-1"] = {
            "file_id": "pic-1",
            "file_path": "photos/pic.jpg",
            "file_size": len(photo_bytes),
        }
        self.telegram.file_bytes["photos/pic.jpg"] = photo_bytes
        self.mcp.send_attachments_result = {
            "threadId": THREAD_ID,
            "messageId": "m-media-1",
            "runId": "r-media-1",
            "status": "running",
        }
        update = {
            "update_id": 910,
            "message": {
                "message_id": 911,
                "from": {"id": int(OWNER_ID), "is_bot": False},
                "chat": {"id": int(OWNER_ID), "type": "private"},
                "photo": [{"file_id": "pic-1", "width": 100, "height": 100}],
            },
        }
        self.assertEqual(self.bridge.process_update(update), "forwarded")
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertTrue(
            self.bridge.state.is_bridge_originated({"messageId": "m-media-1"})
        )
        self.assertTrue(
            self.bridge.state.is_bridge_originated({"runId": "r-media-1"})
        )
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(21, "saw your photo", item_id="a-21")
                ],
                "nextPosition": 21,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(self.telegram.sent, [(OWNER_ID, "saw your photo")])

    def test_owner_t3_text_and_attachment_only_flip_back_to_t3(self):
        # Case 1: T3 UI text message flips back to "t3".
        self.bridge.state.seed_outbound(THREAD_ID, 30)
        self.bridge.state.record_bridge_inbound("m-1", "r-1")
        self.mcp.message_pages.append(
            {
                "items": [
                    self.user_item(31, "switching back to t3"),
                    assistant_item(32, "should not mirror", item_id="a-32"),
                ],
                "nextPosition": 32,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        health = json.loads(self.health_file.read_text(encoding="utf-8"))
        self.assertEqual(health["active_channel"], "t3")

        # Case 2: T3 UI attachment-only message (empty / None text) also flips back to "t3".
        for pos, empty_text in ((33, ""), (35, None)):
            self.bridge.state.record_bridge_inbound(f"m-{pos}", f"r-{pos}")
            self.assertEqual(self.bridge.state.active_channel(), "telegram")
            self.mcp.message_pages.append(
                {
                    "items": [
                        self.user_item(pos, empty_text, created_by="user", creation_source="web"),
                        assistant_item(pos + 1, "silent reply", item_id=f"a-{pos+1}"),
                    ],
                    "nextPosition": pos + 1,
                    "hasMore": False,
                }
            )
            self.assertEqual(self.bridge.poll_outbound_once(), 0)
            self.assertEqual(self.telegram.sent, [])
            self.assertEqual(self.bridge.state.active_channel(), "t3")

        # Normal human text mentioning "Delegated tasks" still flips back to "t3".
        self.bridge.state.record_bridge_inbound("m-40", "r-40")
        self.mcp.message_pages.append(
            {
                "items": [
                    self.user_item(37, "Delegated tasks look good today"),
                    assistant_item(38, "silent reply", item_id="a-38"),
                ],
                "nextPosition": 38,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 0)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.telegram.sent, [])

    def test_inter_agent_and_automated_messages_do_not_flip_telegram(self):
        self.bridge.state.seed_outbound(THREAD_ID, 50)
        self.bridge.state.record_bridge_inbound("m-tg-50", "r-tg-50")
        self.mcp.message_pages.append(
            {
                "items": [
                    # Real T3 MCP inter-agent message (raw text, no prefix)
                    self.user_item(
                        51,
                        "status update from worker",
                        created_by="agent",
                        creation_source="mcp",
                        sender_thread_id="mcp:launch:worker-1",
                    ),
                    # Inter-agent prefix defense-in-depth (even without metadata)
                    self.user_item(
                        52,
                        '[T3 Code: the agent in T3 thread "abc" sent this message, not the user.]\n\nHi',
                        created_by=None,
                        creation_source=None,
                    ),
                    # T3 tools prefix defense-in-depth (even without metadata)
                    self.user_item(
                        53,
                        "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\nPing",
                        created_by=None,
                        creation_source=None,
                    ),
                    # Scheduled task prefix defense-in-depth
                    self.user_item(
                        54,
                        '[T3 Code: scheduled task "sched-1" sent this prompt, not the user typing in this chat.]\n\nCheck',
                        created_by=None,
                        creation_source=None,
                    ),
                    # System message (moe(d) -> createdBy: "system")
                    self.user_item(
                        55,
                        "system note",
                        created_by="system",
                        creation_source="server",
                    ),
                    # Server resume / automated user-role message
                    self.user_item(
                        56,
                        "",
                        created_by="user",
                        creation_source="server",
                    ),
                    # Delegated task completion as notification item
                    {
                        "position": 57,
                        "itemId": "notif-57",
                        "type": "notification",
                        "status": "completed",
                        "text": 'Delegated task finished. Read the result with task_status {"taskId":"t-1"}',
                    },
                    # Delegated task completion / question as user_message without metadata
                    self.user_item(
                        58,
                        'Delegated task finished. Read the result with task_status {"taskId":"t-2"}',
                        created_by=None,
                        creation_source=None,
                    ),
                    self.user_item(
                        59,
                        "Delegated task t-3 asked a question and is still working.",
                        created_by=None,
                        creation_source=None,
                    ),
                    # Inherited user_message from fork/handoff
                    self.user_item(
                        60,
                        "historical inherited prompt",
                        visibility="inherited",
                    ),
                    assistant_item(
                        61, "still mirroring to telegram", item_id="a-61"
                    ),
                ],
                "nextPosition": 61,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertEqual(
            self.telegram.sent, [(OWNER_ID, "still mirroring to telegram")]
        )

    def test_mixed_page_ordering_forwards_before_flip_and_suppresses_after(self):
        self.bridge.state.seed_outbound(THREAD_ID, 70)
        self.bridge.state.record_bridge_inbound("m-tg-70", "r-tg-70")
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(71, "for telegram", item_id="a-71"),
                    self.user_item(72, "now chatting in t3"),
                    assistant_item(
                        73,
                        "for t3 only",
                        item_id="a-73",
                        truncated=True,
                        next_offset=11,
                    ),
                ],
                "nextPosition": 73,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(self.telegram.sent, [(OWNER_ID, "for telegram")])
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.bridge.state.outbound_cursor(THREAD_ID), 73)
        self.assertTrue(self.bridge.state.is_seen("a-71"))
        self.assertTrue(self.bridge.state.is_seen("a-73"))
        # Must not fetch continuation chunks for suppressed assistant message.
        self.assertFalse(
            any(
                name == "t3_thread_read" and "itemId" in args
                for name, args in self.mcp.calls
            )
        )

    def test_bridge_originated_echo_does_not_flip_telegram(self):
        self.bridge.state.seed_outbound(THREAD_ID, 80)
        self.bridge.state.record_bridge_inbound("m-echo", "r-echo")
        self.mcp.message_pages.append(
            {
                "items": [
                    # Matches recorded messageId (even if createdBy/creationSource omitted)
                    self.user_item(
                        81,
                        "echo by messageId",
                        message_id="m-echo",
                        created_by=None,
                        creation_source=None,
                    ),
                    # Matches recorded runId
                    self.user_item(
                        82,
                        "echo by runId",
                        run_id="r-echo",
                        created_by=None,
                        creation_source=None,
                    ),
                    # Matches clientRequestId prefix "tg-"
                    self.user_item(
                        83,
                        "echo by clientRequestId",
                        client_request_id="tg-999",
                        created_by=None,
                        creation_source=None,
                    ),
                    assistant_item(84, "reply after echoes", item_id="a-84"),
                ],
                "nextPosition": 84,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertEqual(
            self.telegram.sent, [(OWNER_ID, "reply after echoes")]
        )

    def test_thread_repoint_resets_channel_and_clears_bridge_ids(self):
        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.bridge.state.record_bridge_inbound("m-old", "r-old")
        self.assertEqual(self.bridge.state.active_channel(), "telegram")

        new_mcp = FakeMCP()
        new_mcp.seed_items = [
            {"position": 5, "itemId": "seed-new", "type": "checkpoint"}
        ]
        self.mcp = new_mcp
        repointed = self.make_bridge(thread_id="mcp:launch:new-thread")
        self.assertEqual(repointed.poll_outbound_once(), 0)
        self.assertEqual(repointed.state.active_channel(), "t3")
        self.assertFalse(
            repointed.state.is_bridge_originated({"messageId": "m-old"})
        )
        self.assertFalse(
            repointed.state.is_bridge_originated({"runId": "r-old"})
        )

    def test_initial_seed_preserves_concurrent_inbound_telegram_flip(self):
        # Inbound Telegram arrives before the very first seed completes.
        self.bridge.state.record_bridge_inbound("m-early", "r-early")
        self.mcp.seed_items = [
            {"position": 10, "itemId": "seed-10", "type": "checkpoint"}
        ]
        self.assertEqual(self.bridge.seed_outbound_cursor(), 10)
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertTrue(
            self.bridge.state.is_bridge_originated({"messageId": "m-early"})
        )

    def test_bridge_id_lists_are_bounded(self):
        store = bridge.StateStore(self.state_file)
        for i in range(bridge.MAX_BRIDGE_IDS + 25):
            store.record_bridge_inbound(f"m-{i}", f"r-{i}")
        snap = store.snapshot()
        self.assertEqual(len(snap["bridge_message_ids"]), bridge.MAX_BRIDGE_IDS)
        self.assertEqual(len(snap["bridge_run_ids"]), bridge.MAX_BRIDGE_IDS)
        self.assertFalse(store.is_bridge_originated({"messageId": "m-0"}))
        self.assertTrue(
            store.is_bridge_originated(
                {"messageId": f"m-{bridge.MAX_BRIDGE_IDS + 24}"}
            )
        )


class AttentionDashboardBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "state" / "t3-chat-bridge.json"
        self.attention_file = self.root / "state" / "attention.json"
        self.health_file = self.root / "health.json"
        self.logs = []
        self.telegram = FakeTelegram()
        self.mcp = FakeMCP()
        self.now_epoch = [1_700_000_000.0]
        self.bridge = self.make_bridge()

    def make_bridge(self, *, state=None, **overrides):
        config_kwargs = {
            "telegram_token": BOT_TOKEN,
            "owner_id": OWNER_ID,
            "mcp_url": "http://127.0.0.1:3773/mcp",
            "mcp_token": MCP_TOKEN,
            "thread_id": THREAD_ID,
            "state_file": self.state_file,
            "attention_file": self.attention_file,
            "health_file": self.health_file,
            "poll_interval": 0.01,
            "long_poll_timeout": 0,
            "max_attempts": 2,
            "backoff_base": 0.0,
            "max_backoff": 0.0,
            "dashboard_enabled": True,
            "dashboard_pin": True,
            "dashboard_alerts": True,
        }
        config_kwargs.update(overrides)
        config = bridge.BridgeConfig(**config_kwargs)
        return bridge.Bridge(
            config,
            state or bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            time_fn=lambda: self.now_epoch[0],
            sleep_fn=lambda _: None,
            log_fn=lambda event, **fields: self.logs.append(
                {"event": event, **fields}
            ),
        )

    def add_item(self, item_id, **fields):
        item = {
            "id": item_id,
            "category": "Decisions / Blockers",
            "title": "Waiting on you: Build",
            "detail": "Thread blocked",
            "severity": "urgent",
            "source": "test",
            "notify": False,
        }
        item.update(fields)
        return attention.upsert_item(
            item, state_file=self.attention_file
        )

    def test_dashboard_created_edited_in_place_and_deduplicated(self):
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        self.assertEqual(len(self.telegram.html_sent), 1)
        created = self.telegram.html_sent[0]
        self.assertTrue(created["disable_notification"])
        self.assertIn("All clear", created["html"])
        self.assertEqual(
            created["reply_markup"]["inline_keyboard"][0][0],
            {
                "text": "Refresh",
                "callback_data": attention.CARD_REFRESH_CALLBACK,
            },
        )
        self.assertEqual(len(self.telegram.pinned), 1)
        self.assertTrue(self.telegram.pinned[0]["disable_notification"])
        dashboard = self.bridge.state.dashboard_state()
        self.assertEqual(dashboard["message_id"], created["message_id"])
        self.assertIsNotNone(dashboard["last_hash"])
        self.assertEqual(
            [entry["message_id"] for entry in self.bridge.state.sent_messages()],
            [created["message_id"]],
        )
        cards = self.bridge.state.card_messages()
        self.assertEqual(list(cards.keys()), [attention.CARD_STATUS_KEY])
        self.assertEqual(cards[attention.CARD_STATUS_KEY]["kind"], "status")
        self.assertTrue(cards[attention.CARD_STATUS_KEY]["content_hash"])

        calls_before = len(self.telegram.calls)
        self.assertEqual(
            self.bridge.sync_dashboard(now=self.now_epoch[0] + 60),
            "unchanged",
        )
        self.assertEqual(len(self.telegram.html_sent), 1)
        self.assertEqual(self.telegram.edits, [])
        self.assertEqual(len(self.telegram.calls), calls_before)

        self.add_item(
            "thread-1",
            detail="Blocked <b>&</b>",
            url="https://example.com/x?a=1&b=2",
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        self.assertEqual(len(self.telegram.html_sent), 2)
        self.assertEqual(len(self.telegram.edits), 1)
        edited = self.telegram.edits[0]
        self.assertEqual(edited["message_id"], dashboard["message_id"])
        self.assertIn("Needs your attention", edited["html"])
        self.assertIn("1 item", edited["html"])
        self.assertNotIn("Waiting on you: Build", edited["html"])
        self.assertEqual(
            edited["reply_markup"]["inline_keyboard"][0][0]["text"],
            "Refresh",
        )
        item_card = self.telegram.html_sent[1]
        self.assertIn("Waiting on you: Build", item_card["html"])
        self.assertIn("&lt;b&gt;&amp;&lt;/b&gt;", item_card["html"])
        self.assertNotIn(
            "https://example.com/x?a=1&b=2", item_card["html"]
        )
        buttons = item_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            buttons[0],
            {"text": "Open", "url": "https://example.com/x?a=1&b=2"},
        )
        self.assertEqual(buttons[1]["text"], "Done")
        self.assertTrue(
            buttons[1]["callback_data"].startswith(
                attention.CARD_DISMISS_PREFIX
            )
        )
        self.assertLessEqual(
            attention.callback_data_bytes(buttons[1]["callback_data"]), 64
        )
        self.assertEqual(
            self.bridge.state.dashboard_state()["last_hash"],
            attention.render_dashboard_cards(
                attention.active_items(state_file=self.attention_file)
            )[0]["content_hash"],
        )
        self.assertEqual(self.bridge.sync_dashboard(), "unchanged")
        self.assertEqual(len(self.telegram.edits), 1)

        self.assertTrue(
            attention.resolve_item(
                "thread-1", state_file=self.attention_file
            )
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        self.assertEqual(len(self.telegram.edits), 2)
        self.assertIn("All clear", self.telegram.edits[1]["html"])
        self.assertEqual(
            [entry["message_id"] for entry in self.telegram.deleted],
            [item_card["message_id"]],
        )
        self.assertEqual(
            list(self.bridge.state.card_messages().keys()),
            [attention.CARD_STATUS_KEY],
        )
        self.assertEqual(
            [entry["message_id"] for entry in self.bridge.state.sent_messages()],
            [dashboard["message_id"]],
        )

        reloaded = bridge.StateStore(self.state_file)
        self.assertEqual(
            reloaded.dashboard_state()["message_id"],
            dashboard["message_id"],
        )
        self.assertEqual(
            list(reloaded.card_messages().keys()),
            [attention.CARD_STATUS_KEY],
        )

    def test_dashboard_recreates_missing_target_and_tolerates_pin_error(self):
        self.bridge.sync_dashboard()
        old_message_id = self.bridge.state.dashboard_state()["message_id"]
        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message to edit not found",
        )
        self.add_item("thread-2")
        self.assertEqual(self.bridge.sync_dashboard(), "recreated")
        new_message_id = self.bridge.state.dashboard_state()["message_id"]
        self.assertNotEqual(new_message_id, old_message_id)
        self.assertEqual(len(self.telegram.html_sent), 3)
        self.assertIn("dashboard_recreated", self.event_names())
        self.assertEqual(len(self.telegram.pinned), 2)
        self.assertEqual(
            self.telegram.pinned[-1]["message_id"], new_message_id
        )
        self.assertEqual(
            len(self.bridge.state.card_messages()), 2
        )

        self.telegram.pin_error = bridge.TelegramError(
            "pinChatMessage", code=400, description="Bad Request: not enough rights"
        )
        self.bridge.state.clear_card_messages()
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        self.assertEqual(len(self.telegram.html_sent), 5)
        self.assertIsNotNone(
            self.bridge.state.dashboard_state()["message_id"]
        )
        self.assertIsNotNone(
            self.bridge.state.card_messages().get("status")
        )
        self.assertIn("dashboard_pin_error", self.event_names())

    def test_dashboard_message_not_modified_is_noop_success(self):
        self.bridge.sync_dashboard()
        self.add_item("thread-3")
        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message is not modified",
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        self.assertEqual(len(self.telegram.html_sent), 2)
        self.assertEqual(
            self.bridge.state.dashboard_state()["last_hash"],
            attention.render_dashboard_cards(
                attention.active_items(state_file=self.attention_file)
            )[0]["content_hash"],
        )
        self.telegram.edit_error = None
        calls_before = len(self.telegram.calls)
        self.assertEqual(self.bridge.sync_dashboard(), "unchanged")
        self.assertEqual(len(self.telegram.calls), calls_before)

    def test_urgent_alert_sent_once_deduped_across_refreshes_and_restarts(self):
        self.bridge.sync_dashboard()
        self.add_item(
            "gcp-credits-low",
            category="Quota / Health Warnings",
            title="GCP credits low",
            detail="$40 left",
            severity="urgent",
            notify=True,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        alerts = [
            entry
            for entry in self.telegram.html_sent
            if not entry["disable_notification"]
        ]
        self.assertEqual(len(alerts), 1)
        self.assertIn("GCP credits low", alerts[0]["html"])
        item = attention.get_item(
            "gcp-credits-low", state_file=self.attention_file
        )
        self.assertIsNotNone(item["alerted_fingerprint"])

        self.bridge.sync_dashboard()
        self.assertEqual(
            len(
                [
                    entry
                    for entry in self.telegram.html_sent
                    if not entry["disable_notification"]
                ]
            ),
            1,
        )

        attention.upsert_item(
            {"id": "gcp-credits-low", "detail": "balance changed"},
            state_file=self.attention_file,
        )
        self.bridge.sync_dashboard()
        self.assertEqual(
            len(
                [
                    entry
                    for entry in self.telegram.html_sent
                    if not entry["disable_notification"]
                ]
            ),
            1,
        )

        restarted = self.make_bridge(state=bridge.StateStore(self.state_file))
        self.assertEqual(restarted.sync_dashboard(), "unchanged")
        self.assertEqual(
            len(
                [
                    entry
                    for entry in self.telegram.html_sent
                    if not entry["disable_notification"]
                ]
            ),
            1,
        )

        attention.resolve_item(
            "gcp-credits-low", state_file=self.attention_file
        )
        restarted.sync_dashboard()
        self.add_item(
            "gcp-credits-low",
            category="Quota / Health Warnings",
            title="GCP credits low",
            detail="$40 left",
            severity="urgent",
            notify=True,
        )
        restarted.sync_dashboard()
        self.assertEqual(
            len(
                [
                    entry
                    for entry in self.telegram.html_sent
                    if not entry["disable_notification"]
                ]
            ),
            2,
        )

    def test_routine_outbound_suppressed_while_real_replies_forward(self):
        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.bridge.state.set_active_channel("telegram")
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(
                        11,
                        "All clear — Updated 2027-01-01 10:00 UTC",
                        item_id="routine-1",
                    ),
                    assistant_item(
                        12, "Here is the real answer", item_id="real-1"
                    ),
                ],
                "nextPosition": 12,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, "Here is the real answer")],
        )
        self.assertTrue(self.bridge.state.is_seen("routine-1"))
        suppressed = [
            entry
            for entry in self.logs
            if entry["event"] == "outbound_suppressed"
            and entry.get("reason") == "routine_status"
        ]
        self.assertEqual(len(suppressed), 1)
        self.assertNotIn("All clear", json.dumps(self.logs))

    def test_clear_intercepted_locally_deletes_recent_and_resets_dashboard(self):
        now = self.now_epoch[0]
        self.bridge.state.set_active_channel("telegram")
        self.bridge.state.set_telegram_offset(500)
        self.bridge.state.record_sent_messages(
            [101, 102], sent_at=now - 3600
        )
        self.bridge.state.record_sent_messages(
            [103], sent_at=now - 49 * 3600
        )
        self.bridge.state.record_sent_messages([104], sent_at=now - 10)
        self.bridge.state.set_dashboard_message(104, "oldhash")
        self.add_item("thread-clear")

        result = self.bridge.process_update(
            owner_update(600, "/clear@test_bot")
        )
        self.assertEqual(result, "cleared")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertEqual(self.bridge.state.telegram_offset(), 601)
        deleted_ids = [
            entry["message_id"] for entry in self.telegram.deleted
        ]
        for message_id in (101, 102, 104, 601):
            self.assertIn(message_id, deleted_ids)
        self.assertNotIn(103, deleted_ids)
        self.assertNotIn(
            103,
            [entry["message_id"] for entry in self.telegram.delete_attempts],
        )

        self.assertEqual(len(self.telegram.html_sent), 2)
        fresh = self.telegram.html_sent[0]
        item_card = self.telegram.html_sent[1]
        self.assertTrue(fresh["disable_notification"])
        self.assertTrue(item_card["disable_notification"])
        self.assertIn("Waiting on you: Build", item_card["html"])
        self.assertIn("48h", fresh["html"])
        self.assertIn("dashboard refreshed", fresh["html"])
        self.assertIn("1 item", fresh["html"])
        self.assertEqual(len(self.telegram.pinned), 1)
        dashboard = self.bridge.state.dashboard_state()
        self.assertEqual(dashboard["message_id"], fresh["message_id"])
        self.assertIsNotNone(dashboard["last_hash"])
        self.assertEqual(
            [entry["message_id"] for entry in self.bridge.state.sent_messages()],
            [fresh["message_id"], item_card["message_id"]],
        )
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["deleted"], 4)
        self.assertEqual(clear_log["skipped"], 1)
        self.assertEqual(clear_log["missing"], 0)
        self.assertEqual(clear_log["failed"], 0)
        self.assertTrue(clear_log["command_deleted"])

    def test_clear_tolerates_deletion_errors_and_keeps_channel(self):
        now = self.now_epoch[0]
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(700)
        self.bridge.state.record_sent_messages(
            [201], sent_at=now - 10
        )
        self.telegram.delete_error = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: chat not found",
        )
        result = self.bridge.process_update(owner_update(710, "/clear"))
        self.assertEqual(result, "cleared")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.bridge.state.telegram_offset(), 711)
        self.assertEqual(self.telegram.deleted, [])
        self.assertEqual(len(self.telegram.html_sent), 1)
        self.assertIn("All clear", self.telegram.html_sent[0]["html"])
        self.assertIn("could not be deleted", self.telegram.html_sent[0]["html"])
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertGreater(clear_log["failed"], 0)
        self.assertFalse(clear_log["command_deleted"])

    def test_clear_command_variants_with_whitespace_are_local(self):
        self.bridge.state.set_telegram_offset(900)
        variants = (" /clear ", "/clear@test_bot", "\n/clear@TestBot\t", "/CLEAR")
        for index, text in enumerate(variants):
            self.assertEqual(
                self.bridge.process_update(
                    owner_update(900 + index, text)
                ),
                "cleared",
                text,
            )
            self.assertEqual(self.mcp.calls, [])
            self.assertEqual(self.bridge.state.telegram_offset(), 901 + index)
        self.assertEqual(self.telegram.delete_attempts[0]["message_id"], 901)

    def test_clear_prunes_missing_messages_and_shows_feedback(self):
        now = self.now_epoch[0]
        self.bridge.state.set_telegram_offset(1000)
        self.bridge.state.record_sent_messages(
            [301, 302, 303], sent_at=now - 60
        )
        self.bridge.state.record_sent_messages(
            [304], sent_at=now - 49 * 3600
        )
        self.telegram.delete_errors = {
            301: bridge.TelegramError(
                "deleteMessage",
                code=400,
                description="Bad Request: message to delete not found",
            ),
            302: bridge.TelegramError(
                "deleteMessage",
                code=400,
                description="Bad Request: message can't be deleted",
            ),
        }
        self.add_item("thread-clear-missing")
        result = self.bridge.process_update(
            owner_update(1000, "  /clear  ")
        )
        self.assertEqual(result, "cleared")
        self.assertEqual(self.mcp.calls, [])
        deleted_ids = [
            entry["message_id"] for entry in self.telegram.deleted
        ]
        self.assertIn(303, deleted_ids)
        self.assertIn(1001, deleted_ids)
        self.assertNotIn(301, deleted_ids)
        self.assertNotIn(302, deleted_ids)
        self.assertNotIn(
            304,
            [entry["message_id"] for entry in self.telegram.delete_attempts],
        )
        self.assertEqual(len(self.telegram.html_sent), 2)
        fresh = self.telegram.html_sent[0]
        item_card = self.telegram.html_sent[1]
        self.assertIn("Cleared 2 messages", fresh["html"])
        self.assertIn("2 already deleted or not found", fresh["html"])
        self.assertIn("skipped 1 older than 48h", fresh["html"])
        self.assertIn("Waiting on you: Build", item_card["html"])
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["deleted"], 2)
        self.assertEqual(clear_log["missing"], 2)
        self.assertEqual(clear_log["skipped"], 1)
        self.assertEqual(clear_log["failed"], 0)
        self.assertEqual(clear_log["last_error_code"], 400)
        self.assertTrue(clear_log["last_error_description"])
        self.assertEqual(
            [entry["message_id"] for entry in self.bridge.state.sent_messages()],
            [fresh["message_id"], item_card["message_id"]],
        )

    def test_clear_nothing_tracked_shows_feedback_and_disabled_dashboard_reply(self):
        self.bridge.state.set_telegram_offset(1100)
        self.assertEqual(
            self.bridge.process_update(owner_update(1100, "/clear")),
            "cleared",
        )
        self.assertEqual(len(self.telegram.html_sent), 1)
        fresh = self.telegram.html_sent[0]
        self.assertIn("Nothing tracked to clear", fresh["html"])
        self.assertIn("All clear", fresh["html"])
        self.assertEqual(self.bridge.state.telegram_offset(), 1101)
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["failed"], 0)
        self.assertEqual(clear_log["missing"], 0)

        telegram = FakeTelegram()
        self.telegram = telegram
        other_state_file = self.root / "disabled" / "t3-chat-bridge.json"
        disabled = self.make_bridge(
            state=bridge.StateStore(other_state_file),
            state_file=other_state_file,
            attention_file=other_state_file.parent / "attention.json",
            dashboard_enabled=False,
        )
        self.assertEqual(
            disabled.process_update(owner_update(1200, "/clear")),
            "cleared",
        )
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(len(telegram.html_sent), 1)
        self.assertIn(
            "Nothing tracked to clear.",
            telegram.html_sent[0]["html"],
        )
        self.assertTrue(telegram.html_sent[0]["disable_notification"])
        self.assertEqual(len(disabled.state.sent_messages()), 1)

    def test_clear_recreates_missing_dashboard_and_prunes_missing_id(self):
        now = self.now_epoch[0]
        self.bridge.state.set_telegram_offset(1300)
        self.bridge.state.record_sent_messages([401], sent_at=now - 30)
        self.bridge.state.set_dashboard_message(401, "oldhash")
        self.telegram.delete_errors[401] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        self.add_item("thread-clear-recreate")
        self.assertEqual(
            self.bridge.process_update(owner_update(1300, "/clear")),
            "cleared",
        )
        dashboard = self.bridge.state.dashboard_state()
        self.assertIsNotNone(dashboard["message_id"])
        self.assertNotEqual(dashboard["message_id"], 401)
        self.assertEqual(len(self.telegram.html_sent), 2)
        fresh = self.telegram.html_sent[0]
        item_card = self.telegram.html_sent[1]
        self.assertIn("already deleted or not found", fresh["html"])
        self.assertIn("Waiting on you: Build", item_card["html"])
        self.assertEqual(
            dashboard["message_id"], fresh["message_id"]
        )
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["deleted"], 1)
        self.assertEqual(clear_log["missing"], 1)
        self.assertEqual(clear_log["failed"], 0)
        self.assertTrue(clear_log["command_deleted"])

    def test_clear_deletes_untracked_dashboard_and_sends_fresh_at_bottom(self):
        self.bridge.state.set_active_channel("telegram")
        self.bridge.state.set_telegram_offset(1500)
        self.bridge.state.set_dashboard_message(77, "oldhash")
        self.add_item("thread-clear-untracked")
        result = self.bridge.process_update(owner_update(1500, "/clear"))
        self.assertEqual(result, "cleared")
        self.assertEqual(self.mcp.calls, [])
        deleted_ids = [entry["message_id"] for entry in self.telegram.deleted]
        self.assertIn(77, deleted_ids)
        self.assertIn(1501, deleted_ids)
        self.assertEqual(len(self.telegram.html_sent), 2)
        fresh = self.telegram.html_sent[0]
        item_card = self.telegram.html_sent[1]
        self.assertNotEqual(fresh["message_id"], 77)
        self.assertIn("Waiting on you: Build", item_card["html"])
        self.assertIn("dashboard refreshed", fresh["html"])
        self.assertEqual(
            self.bridge.state.dashboard_state()["message_id"],
            fresh["message_id"],
        )
        self.assertEqual(
            self.telegram.pinned[-1]["message_id"], fresh["message_id"]
        )
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["deleted"], 2)
        self.assertEqual(clear_log["failed"], 0)
        self.assertEqual(self.bridge.state.active_channel(), "telegram")

    def test_dashboard_recreates_on_message_cant_be_edited(self):
        self.add_item("thread-edit-missing")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        old_id = self.bridge.state.dashboard_state()["message_id"]
        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message can't be edited",
        )
        self.add_item("thread-edit-missing-2")
        self.assertEqual(self.bridge.sync_dashboard(), "recreated")
        new_id = self.bridge.state.dashboard_state()["message_id"]
        self.assertNotEqual(new_id, old_id)
        self.assertEqual(len(self.telegram.html_sent), 4)
        self.assertEqual(self.telegram.pinned[-1]["message_id"], new_id)
        self.assertIn("dashboard_recreated", self.event_names())

    def test_start_intercepted_locally_refreshes_dashboard_and_preserves_channel(self):
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(1400)
        self.add_item("thread-start")
        self.assertEqual(
            self.bridge.sync_dashboard(now=now, sync_tracker=False), "created"
        )
        first_cards = dict(self.bridge.state.card_messages())
        self.assertEqual(set(first_cards), {"status", "item:thread-start"})
        self.assertEqual(len(self.telegram.html_sent), 2)
        variants = ("/start", "  /start@test_bot  ", "/start deep-link-arg", "/START")
        for index, text in enumerate(variants):
            update_id = 1400 + index
            previous_ids = [
                entry["message_id"]
                for entry in self.telegram.html_sent[-2:]
            ]
            result = self.bridge.process_update(owner_update(update_id, text))
            self.assertEqual(result, "started", text)
            self.assertEqual(self.bridge.state.telegram_offset(), update_id + 1)
            self.assertEqual(self.bridge.state.active_channel(), "t3")
            self.assertEqual(self.mcp.calls, [])
            current_ids = [
                entry["message_id"]
                for entry in self.telegram.html_sent[-2:]
            ]
            self.assertTrue(set(current_ids).isdisjoint(previous_ids))
            deleted_now = [
                entry["message_id"] for entry in self.telegram.deleted
            ]
            for message_id in previous_ids:
                self.assertIn(message_id, deleted_now)
        self.assertEqual(len(self.telegram.edits), 0)
        self.assertEqual(len(self.telegram.html_sent), 10)
        self.assertEqual(
            set(self.bridge.state.card_messages()),
            {"status", "item:thread-start"},
        )
        latest_cards = self.telegram.html_sent[-2:]
        self.assertIn("Waiting on you: Build", latest_cards[1]["html"])
        self.assertIn(
            "Refresh", json.dumps(latest_cards[0]["reply_markup"])
        )
        start_logs = [
            entry for entry in self.logs if entry["event"] == "start_command"
        ]
        self.assertEqual(len(start_logs), len(variants))
        self.assertTrue(
            all(entry["dashboard_action"] == "created" for entry in start_logs)
        )
        self.assertTrue(
            all(entry["cards_deleted"] == 2 for entry in start_logs)
        )
        deleted_ids = [entry["message_id"] for entry in self.telegram.deleted]
        for index in range(len(variants)):
            self.assertIn(1401 + index, deleted_ids)
        self.assertNotIn(
            "active_channel_changed",
            [entry["event"] for entry in self.logs],
        )

        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message to edit not found",
        )
        before_start_status = self.bridge.state.dashboard_state()[
            "message_id"
        ]
        self.assertEqual(
            self.bridge.process_update(owner_update(1410, "/start")),
            "started",
        )
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(len(self.telegram.html_sent), 12)
        fresh = self.telegram.html_sent[-2]
        self.assertEqual(
            self.bridge.state.dashboard_state()["message_id"],
            fresh["message_id"],
        )
        self.assertNotEqual(fresh["message_id"], before_start_status)
        self.assertEqual(
            self.telegram.pinned[-1]["message_id"], fresh["message_id"]
        )
        self.assertEqual(len(self.telegram.edits), 0)

    def test_dashboard_renders_gcp_credit_burn_and_corrupt_files_safely(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        state_dir = self.state_file.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        billing_code = "DEMO-BILLING-REFERENCE-0123456789ABCDEF"
        state_payload = {
            "accounts": [
                {
                    "id": "primary",
                    "label": "Primary",
                    "currency": "SGD",
                    "total_remaining": 300.0,
                    "error": None,
                    "billing_account": billing_code,
                    "project": "demo-project",
                    "console_url": (
                        "https://console.cloud.google.com/billing/"
                        f"{billing_code}/credits"
                    ),
                    "credits": [
                        {
                            "display_name": "GCP Free Credit",
                            "remaining": 300.0,
                            "value": 300.0,
                            "currency": "SGD",
                            "end_time": (now + timedelta(days=20)).isoformat(),
                            "active": True,
                        }
                    ],
                },
                {
                    "id": "secondary",
                    "label": "Second account",
                    "currency": "",
                    "total_remaining": None,
                    "error": "Google session is not signed in",
                    "credits": [],
                },
            ]
        }
        (state_dir / "gcp-credits.json").write_text(
            json.dumps(state_payload), encoding="utf-8"
        )
        snapshots_payload = {
            "version": 1,
            "samples": [
                {
                    "at": (now - timedelta(days=2)).isoformat(),
                    "account_id": "primary",
                    "currency": "SGD",
                    "total_remaining": 320.0,
                },
                {
                    "at": now.isoformat(),
                    "account_id": "primary",
                    "currency": "SGD",
                    "total_remaining": 300.0,
                },
            ],
        }
        (state_dir / "gcp-credits-snapshots.json").write_text(
            json.dumps(snapshots_payload), encoding="utf-8"
        )
        self.assertEqual(
            self.bridge.sync_dashboard(now=now, sync_tracker=False), "created"
        )
        rendered = self.telegram.html_sent[0]["html"]
        self.assertIn("GCP Credit Burn", rendered)
        self.assertIn("Primary: SGD 300.00", rendered)
        self.assertIn("✓ lasts past expiry (+SGD 100.00 left)", rendered)
        self.assertNotIn(billing_code, rendered)
        self.assertNotIn("demo-project", rendered)
        self.assertNotIn("Second account", rendered)
        self.assertLessEqual(attention.utf16_len(rendered), 4096)

        (state_dir / "gcp-credits-snapshots.json").write_text(
            "{bad json", encoding="utf-8"
        )
        self.assertEqual(
            self.bridge.sync_dashboard(now=now, sync_tracker=False), "edited"
        )
        edited = self.telegram.edits[0]["html"]
        self.assertIn("GCP Credit Burn", edited)
        self.assertIn("collecting", edited)

        (state_dir / "gcp-credits.json").unlink()
        self.assertEqual(
            self.bridge.sync_dashboard(now=now, sync_tracker=False), "edited"
        )
        without_credit = self.telegram.edits[1]["html"]
        self.assertNotIn("GCP Credit Burn", without_credit)
        self.assertIn("All clear", without_credit)

    def test_tracker_sync_seeds_silently_then_alerts_only_new_items(self):
        board_one = {
            "portals": [
                {
                    "id": "p1",
                    "name": "DemoPortal",
                    "open": True,
                    "url": "https://portal.example/",
                    "reason": "",
                },
                {
                    "id": "p2",
                    "name": "OtherPortal",
                    "open": True,
                    "url": "https://other.example/",
                    "reason": "",
                },
            ],
            "bugs": [
                {
                    "id": 1,
                    "title": "XSS in login",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/1",
                },
                {
                    "id": 2,
                    "title": "SQL injection",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p2",
                    "verification_url": "https://example.com/verify/2",
                },
            ],
        }
        bridge_instance = self.make_bridge(
            tracker_url="https://tracker.example/api/board",
            tracker_public_url="https://tracker.example",
            tracker_timeout=17.5,
            dashboard_alerts=True,
        )
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_one
        ) as fetch:
            self.assertEqual(bridge_instance.sync_dashboard(), "created")
        fetch.assert_called_once_with(
            "https://tracker.example/api/board", timeout=17.5
        )
        self.assertEqual(len(bridge_instance.telegram.html_sent), 2)
        status_entry, bounty_entry = bridge_instance.telegram.html_sent
        self.assertIn("2 items", status_entry["html"])
        dashboard_html = bounty_entry["html"]
        self.assertIn("2 bounty approvals ready", dashboard_html)
        self.assertIn("DemoPortal 1", dashboard_html)
        self.assertIn("OtherPortal 1", dashboard_html)
        self.assertEqual(
            bounty_entry["reply_markup"]["inline_keyboard"][0],
            [{"text": "Open tracker", "url": "https://tracker.example"}],
        )
        alerts = [
            entry
            for entry in bridge_instance.telegram.html_sent
            if not entry["disable_notification"]
        ]
        self.assertEqual(alerts, [])
        items = attention.active_items(state_file=self.attention_file)
        self.assertEqual(len(items), 2)
        self.assertTrue(
            all(item["alerted_fingerprint"] for item in items)
        )
        self.assertEqual(
            attention.pending_alert_items(state_file=self.attention_file),
            [],
        )
        state = json.loads(self.attention_file.read_text())
        self.assertIn("bug_tracker", state["seeded_sources"])

        board_two = {
            "portals": board_one["portals"],
            "bugs": board_one["bugs"]
            + [
                {
                    "id": 3,
                    "title": "Open redirect",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/3",
                }
            ],
        }
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ):
            self.assertEqual(bridge_instance.sync_dashboard(), "edited")
        alerts = [
            entry
            for entry in bridge_instance.telegram.html_sent
            if not entry["disable_notification"]
        ]
        self.assertEqual(len(alerts), 1)
        self.assertIn("Bounty #3", alerts[0]["html"])
        self.assertNotIn("Bounty #1", alerts[0]["html"])
        self.assertEqual(
            attention.pending_alert_items(state_file=self.attention_file),
            [],
        )
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ):
            self.assertEqual(
                bridge_instance.sync_dashboard(), "unchanged"
            )
        restarted = self.make_bridge(
            state=bridge.StateStore(self.state_file),
            tracker_url="https://tracker.example/api/board",
            tracker_public_url="https://tracker.example",
            dashboard_alerts=True,
        )
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ):
            self.assertEqual(restarted.sync_dashboard(), "unchanged")
        all_alerts = [
            entry
            for entry in self.telegram.html_sent
            if not entry["disable_notification"]
        ]
        self.assertEqual(len(all_alerts), 1)

    def test_cards_group_bounties_and_render_separate_item_cards(self):
        bounty_ids = []
        for index in range(17):
            if index < 10:
                portal = "Portal Alpha"
            elif index == 10:
                portal = "Portal Beta"
            else:
                portal = "Portal Gamma"
            item_id = f"bounty-approval-{index}"
            bounty_ids.append(item_id)
            attention.upsert_item(
                {
                    "id": item_id,
                    "category": "Approvals / Bounty",
                    "title": f"Approval needed: Bounty #{index}",
                    "detail": "$100 estimated",
                    "url": f"https://example.com/bounty/{index}",
                    "severity": "urgent",
                    "source": "bug_tracker",
                    "notify": False,
                    "portal": portal,
                },
                state_file=self.attention_file,
            )
        attention.upsert_item(
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "The saved login has expired",
                "url": "https://example.com/login",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        attention.upsert_item(
            {
                "id": "blocker-one",
                "category": "Decisions / Blockers",
                "title": "Waiting on you: Build",
                "detail": "Blocked",
                "url": "https://example.com/blocker",
                "severity": "urgent",
                "source": "test",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        attention.upsert_item(
            {
                "id": "notify-one",
                "category": "Updates",
                "title": "Deploy notice",
                "detail": "Check logs for details",
                "url": "",
                "severity": "normal",
                "source": "assistant-notify",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards = self.bridge.state.card_messages()
        self.assertEqual(
            list(cards),
            [
                "status",
                "bounty_approvals",
                "item:portal-login-example",
                "item:blocker-one",
                "item:notify-one",
            ],
        )
        self.assertEqual(len(self.telegram.html_sent), 5)
        all_html = "".join(
            entry["html"] for entry in self.telegram.html_sent
        )
        for index in range(17):
            self.assertNotIn(
                f"Approval needed: Bounty #{index}", all_html
            )
        for item_id in bounty_ids:
            self.assertNotIn(f"item:{item_id}", cards)
        status_entry = self.telegram.html_sent[0]
        self.assertIn("Needs your attention", status_entry["html"])
        self.assertIn("20 items", status_entry["html"])
        self.assertEqual(
            status_entry["reply_markup"]["inline_keyboard"][0][0],
            {
                "text": "Refresh",
                "callback_data": attention.CARD_REFRESH_CALLBACK,
            },
        )
        bounty_entry = self.telegram.html_sent[1]
        self.assertEqual(
            bounty_entry["html"],
            "<b>17 bounty approvals ready</b>\n"
            "Portal Alpha 10 · Portal Beta 1 · Portal Gamma 6",
        )
        bounty_button = bounty_entry["reply_markup"][
            "inline_keyboard"
        ][0][0]
        self.assertEqual(bounty_button["text"], "Open tracker")
        self.assertTrue(
            bounty_button["url"].startswith("https://")
        )
        login_entry = self.telegram.html_sent[2]
        blocker_entry = self.telegram.html_sent[3]
        notify_entry = self.telegram.html_sent[4]
        self.assertIn("Sign in to Example BBP", login_entry["html"])
        login_buttons = login_entry["reply_markup"][
            "inline_keyboard"
        ][0]
        self.assertEqual(
            login_buttons[0],
            {"text": "Sign in", "url": "https://example.com/login"},
        )
        self.assertEqual(login_buttons[1]["text"], "Done")
        self.assertEqual(
            blocker_entry["reply_markup"]["inline_keyboard"][0][0],
            {"text": "Open", "url": "https://example.com/blocker"},
        )
        self.assertEqual(
            blocker_entry["reply_markup"]["inline_keyboard"][0][1][
                "text"
            ],
            "Done",
        )
        self.assertEqual(
            len(notify_entry["reply_markup"]["inline_keyboard"][0]),
            1,
        )
        self.assertEqual(
            notify_entry["reply_markup"]["inline_keyboard"][0][0][
                "text"
            ],
            "Dismiss",
        )
        for key, entry in cards.items():
            self.assertIsInstance(entry["message_id"], int)
            self.assertTrue(entry["content_hash"])
            self.assertIsInstance(entry["sent_at"], float)
            if key.startswith("item:"):
                self.assertEqual(entry["kind"], "item")
                self.assertEqual(
                    entry["item_id"], key[len("item:") :]
                )
                self.assertEqual(
                    len(entry["token"]), attention.CARD_TOKEN_LENGTH
                )
        for entry in self.telegram.html_sent:
            markup = json.dumps(entry["reply_markup"])
            self.assertNotIn("callback_data\": \"\"", markup)
            self.assertLessEqual(
                max(
                    [
                        attention.callback_data_bytes(
                            button.get("callback_data", "")
                        )
                        for row in entry["reply_markup"].get(
                            "inline_keyboard", []
                        )
                        for button in row
                    ],
                    default=0,
                ),
                64,
            )
        calls_before = len(self.telegram.calls)
        self.assertEqual(self.bridge.sync_dashboard(), "unchanged")
        self.assertEqual(len(self.telegram.calls), calls_before)

    def test_card_lifecycle_edit_recreate_and_auto_delete(self):
        self.add_item(
            "item-edit",
            category="Logins / Human Gates",
            title="Sign in to Example",
            detail="First detail",
            url="https://example.com/one",
            severity="urgent",
        )
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        self.assertEqual(len(self.telegram.html_sent), 2)
        initial_card = self.bridge.state.card_messages()[
            "item:item-edit"
        ]
        initial_hash = initial_card["content_hash"]
        initial_id = initial_card["message_id"]

        # A URL/markup-only change must still edit the card in place.
        attention.upsert_item(
            {"id": "item-edit", "url": "https://example.com/two"},
            state_file=self.attention_file,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        self.assertEqual(len(self.telegram.edits), 1)
        edited = self.telegram.edits[0]
        self.assertEqual(edited["message_id"], initial_id)
        self.assertEqual(
            edited["reply_markup"]["inline_keyboard"][0][0],
            {"text": "Sign in", "url": "https://example.com/two"},
        )
        edited_card = self.bridge.state.card_messages()[
            "item:item-edit"
        ]
        self.assertNotEqual(edited_card["content_hash"], initial_hash)
        self.assertEqual(
            edited_card["message_id"], initial_id
        )

        # editMessageText target missing recreates the card cleanly.
        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message to edit not found",
        )
        attention.upsert_item(
            {"id": "item-edit", "detail": "Second detail"},
            state_file=self.attention_file,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "recreated")
        recreated_card = self.bridge.state.card_messages()[
            "item:item-edit"
        ]
        self.assertNotEqual(
            recreated_card["message_id"], initial_id
        )
        self.assertEqual(len(self.telegram.html_sent), 3)
        self.assertEqual(
            recreated_card["message_id"],
            self.telegram.html_sent[-1]["message_id"],
        )
        self.assertIn("dashboard_recreated", self.event_names())
        self.assertNotIn(
            initial_id,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        self.telegram.edit_error = None

        # Resolving an item deletes its card individually and prunes benign
        # delete-missing errors without touching the status card.
        resolved_id = recreated_card["message_id"]
        self.telegram.delete_errors[resolved_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        attention.resolve_item(
            "item-edit", state_file=self.attention_file
        )
        self.assertEqual(self.bridge.sync_dashboard(), "edited")
        self.assertNotIn(
            "item:item-edit", self.bridge.state.card_messages()
        )
        self.assertEqual(
            list(self.bridge.state.card_messages()),
            ["status"],
        )
        self.assertEqual(
            self.telegram.delete_attempts[-1]["message_id"],
            resolved_id,
        )
        self.assertIn("All clear", self.telegram.edits[-1]["html"])
        self.assertNotIn(
            resolved_id,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        deleted_logs = [
            entry
            for entry in self.logs
            if entry["event"] == "dashboard_card_deleted"
            and entry.get("card_key") == "item:item-edit"
        ]
        self.assertEqual(deleted_logs[-1]["outcome"], "pruned")

    def test_dismiss_callback_owner_only_and_fingerprint_no_bounce(self):
        self.add_item(
            "portal-login-example",
            category="Logins / Human Gates",
            title="Sign in to Example BBP",
            detail="Session expired",
            url="https://example.com/login",
            severity="urgent",
            notify=False,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards = self.bridge.state.card_messages()
        item_card = cards["item:portal-login-example"]
        item_message_id = item_card["message_id"]
        callback_data = attention.item_done_callback_data(
            "portal-login-example"
        )
        self.assertEqual(
            item_card["token"],
            attention.item_callback_token("portal-login-example"),
        )
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(2000)

        unauthorized = self.bridge.process_update(
            callback_update(
                2000,
                callback_data,
                user_id="999999",
                message_id=item_message_id,
            )
        )
        self.assertEqual(unauthorized, "ignored")
        self.assertEqual(self.bridge.state.telegram_offset(), 2001)
        self.assertEqual(self.telegram.answered, [])
        self.assertIsNotNone(
            attention.get_item(
                "portal-login-example", state_file=self.attention_file
            )
        )
        group_callback = self.bridge.process_update(
            callback_update(
                2001,
                callback_data,
                chat_type="group",
                chat_id="-100123456",
                message_id=item_message_id,
            )
        )
        self.assertEqual(group_callback, "ignored")
        self.assertEqual(self.bridge.state.telegram_offset(), 2002)
        wrong_chat = self.bridge.process_update(
            callback_update(
                2002,
                callback_data,
                user_id=OWNER_ID,
                chat_id="999999",
                message_id=item_message_id,
            )
        )
        self.assertEqual(wrong_chat, "ignored")
        self.assertEqual(self.telegram.answered, [])
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.active_channel(), "t3")

        result = self.bridge.process_update(
            callback_update(
                2003,
                callback_data,
                message_id=item_message_id,
            )
        )
        self.assertEqual(result, "callback")
        self.assertEqual(self.bridge.state.telegram_offset(), 2004)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Done — removed"
        )
        # A live-synced item stays present (hidden) while dismissed so its
        # dismissal can be pruned once the producer resolves it.
        self.assertIsNotNone(
            attention.get_item(
                "portal-login-example", state_file=self.attention_file
            )
        )
        dismissal = self.bridge.state.dismissals()[
            "portal-login-example"
        ]
        self.assertTrue(dismissal["fingerprint"])
        self.assertEqual(
            list(self.bridge.state.card_messages()), ["status"]
        )
        self.assertIn(
            item_message_id,
            [
                entry["message_id"]
                for entry in self.telegram.deleted
            ],
        )
        status_id = self.bridge.state.dashboard_state()["message_id"]
        self.assertEqual(self.telegram.edits[-1]["message_id"], status_id)
        self.assertIn("All clear", self.telegram.edits[-1]["html"])
        self.assertNotIn(
            item_message_id,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )

        # The same live-synced condition bouncing back unchanged stays hidden.
        attention.upsert_item(
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "Session expired",
                "url": "https://example.com/login",
                "severity": "urgent",
                "source": "test",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        html_before = len(self.telegram.html_sent)
        self.assertEqual(
            self.bridge.sync_dashboard(sync_tracker=False), "unchanged"
        )
        self.assertEqual(len(self.telegram.html_sent), html_before)
        self.assertEqual(
            list(self.bridge.state.card_messages()), ["status"]
        )
        self.assertEqual(
            self.bridge.read_health()["dashboard_item_count"], 0
        )

        # Tapping the stale button again answers gracefully.
        stale = self.bridge.process_update(
            callback_update(
                2004,
                callback_data,
                message_id=item_message_id,
            )
        )
        self.assertEqual(stale, "callback")
        self.assertEqual(self.bridge.state.telegram_offset(), 2005)
        self.assertEqual(
            self.telegram.answered[-1]["text"],
            "Item already cleared",
        )

        # A changed condition removes the dismissal and brings the item back.
        attention.upsert_item(
            {"id": "portal-login-example", "detail": "Session expired again"},
            state_file=self.attention_file,
        )
        self.assertEqual(
            self.bridge.sync_dashboard(sync_tracker=False), "edited"
        )
        self.assertNotIn(
            "portal-login-example", self.bridge.state.dismissals()
        )
        restored = self.bridge.state.card_messages()[
            "item:portal-login-example"
        ]
        self.assertIn("1 item", self.telegram.edits[-1]["html"])
        self.assertIn(
            "Session expired again",
            self.telegram.html_sent[-1]["html"],
        )
        self.assertEqual(
            restored["token"],
            attention.item_callback_token("portal-login-example"),
        )

    def test_dismissed_login_items_reappear_after_recovery_and_reexpire(self):
        items = [
            {
                "id": "gcp-credits-login-secondary",
                "category": "Logins / Human Gates",
                "title": "GCP credits sign-in needed: Secondary",
                "detail": "Google session is not signed in",
                "url": "https://example.com/console",
                "severity": "urgent",
                "source": "gcp_credits:login",
                "notify": False,
            },
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "The saved login has expired",
                "url": "https://example.com/login",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": False,
            },
        ]
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(2500)
        update_id = 2500
        for item in items:
            item_id = item["id"]
            card_key = f"item:{item_id}"
            attention.upsert_item(item, state_file=self.attention_file)
            self.bridge.sync_dashboard(sync_tracker=False)
            first_card = self.bridge.state.card_messages()[card_key]
            result = self.bridge.process_update(
                callback_update(
                    update_id,
                    attention.item_done_callback_data(item_id),
                    message_id=first_card["message_id"],
                )
            )
            update_id += 1
            self.assertEqual(result, "callback")
            self.assertIsNotNone(
                attention.get_item(
                    item_id, state_file=self.attention_file
                )
            )
            self.assertIn(item_id, self.bridge.state.dismissals())
            self.assertNotIn(
                card_key, self.bridge.state.card_messages()
            )

            attention.resolve_item(
                item_id, state_file=self.attention_file
            )
            self.bridge.sync_dashboard(sync_tracker=False)
            self.assertNotIn(item_id, self.bridge.state.dismissals())

            attention.upsert_item(
                dict(item), state_file=self.attention_file
            )
            self.bridge.sync_dashboard(sync_tracker=False)
            self.assertIn(
                card_key, self.bridge.state.card_messages()
            )
            recreated = self.bridge.state.card_messages()[card_key]
            self.assertNotEqual(
                recreated["message_id"], first_card["message_id"]
            )
            self.assertIn(
                item["title"], self.telegram.html_sent[-1]["html"]
            )

    def test_persisted_routine_quota_reset_card_auto_deleted(self):
        self.add_item(
            "notify-quota-dead",
            category="Updates",
            title="Earlier status notice",
            detail="Details",
            severity="normal",
            source="assistant-notify",
        )
        self.assertEqual(
            self.bridge.sync_dashboard(sync_tracker=False), "created"
        )
        old_card = self.bridge.state.card_messages()[
            "item:notify-quota-dead"
        ]
        old_id = old_card["message_id"]
        fake_email = "owner" + chr(64) + "example.invalid"
        raw = json.loads(self.attention_file.read_text())
        raw["items"]["notify-quota-dead"] = {
            "id": "notify-quota-dead",
            "category": "Updates",
            "title": (
                f"♻️ Quota reset — provider-a / {fake_email} / "
                "5h: 100% → 14.2%"
            ),
            "detail": (
                "Next reset: 2027-01-02 09:15 UTC "
                "(2027-01-02 10:15 Europe/Oslo)"
            ),
            "url": "",
            "severity": "normal",
            "source": "assistant-notify",
            "updated_at": "2027-01-02T07:12:18+00:00",
            "expires_at": None,
            "notify": False,
            "created_at": "2027-01-02T05:22:29+00:00",
            "alerted_at": None,
            "alerted_fingerprint": None,
        }
        self.attention_file.write_text(json.dumps(raw))

        self.assertEqual(
            self.bridge.sync_dashboard(sync_tracker=False), "edited"
        )
        self.assertEqual(
            list(self.bridge.state.card_messages()), ["status"]
        )
        self.assertIn(
            old_id,
            [entry["message_id"] for entry in self.telegram.deleted],
        )
        deleted = [
            entry
            for entry in self.logs
            if entry["event"] == "dashboard_card_deleted"
            and entry.get("card_key") == "item:notify-quota-dead"
        ]
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0]["outcome"], "deleted")
        self.assertIn("All clear", self.telegram.edits[-1]["html"])
        remaining = json.loads(self.attention_file.read_text())
        self.assertNotIn("notify-quota-dead", remaining["items"])

    def test_dismissed_notify_item_resolves_and_reappears_on_new_incident(self):
        item = {
            "id": "notify-abc123def456",
            "category": "Updates",
            "title": "Deploy notice",
            "detail": "Check logs for details",
            "url": "",
            "severity": "normal",
            "source": "assistant-notify",
            "notify": False,
        }
        card_key = "item:notify-abc123def456"
        attention.upsert_item(item, state_file=self.attention_file)
        self.bridge.sync_dashboard(sync_tracker=False)
        first_card = self.bridge.state.card_messages()[card_key]
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(2600)
        result = self.bridge.process_update(
            callback_update(
                2600,
                attention.item_done_callback_data(item["id"]),
                message_id=first_card["message_id"],
            )
        )
        self.assertEqual(result, "callback")
        self.assertIsNone(
            attention.get_item(
                item["id"], state_file=self.attention_file
            )
        )
        self.assertNotIn(item["id"], self.bridge.state.dismissals())
        self.assertNotIn(
            card_key, self.bridge.state.card_messages()
        )
        attention.upsert_item(dict(item), state_file=self.attention_file)
        self.bridge.sync_dashboard(sync_tracker=False)
        self.assertIn(card_key, self.bridge.state.card_messages())

    def test_recreated_card_deletes_old_message_best_effort(self):
        self.add_item(
            "item-recreate-delete",
            category="Logins / Human Gates",
            title="Sign in to Example",
            detail="First detail",
            url="https://example.com/one",
            severity="urgent",
        )
        self.bridge.sync_dashboard()
        old_card = self.bridge.state.card_messages()[
            "item:item-recreate-delete"
        ]
        old_id = old_card["message_id"]
        self.telegram.edit_error = bridge.TelegramError(
            "editMessageText",
            code=400,
            description="Bad Request: message can't be edited",
        )
        self.telegram.delete_errors[old_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        attention.upsert_item(
            {"id": "item-recreate-delete", "detail": "Second detail"},
            state_file=self.attention_file,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "recreated")
        self.assertIn(
            old_id,
            [
                entry["message_id"]
                for entry in self.telegram.delete_attempts
            ],
        )
        new_card = self.bridge.state.card_messages()[
            "item:item-recreate-delete"
        ]
        self.assertNotEqual(new_card["message_id"], old_id)
        self.assertNotIn(
            old_id,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        self.assertNotIn(
            "dashboard_recreate_delete_error", self.event_names()
        )

    def test_refresh_callback_forces_tracker_sync_without_duplicates(self):
        board_one = {
            "portals": [
                {
                    "id": "p1",
                    "name": "DemoPortal",
                    "open": True,
                    "url": "https://portal.example/",
                    "reason": "",
                }
            ],
            "bugs": [
                {
                    "id": 1,
                    "title": "XSS in login",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/1",
                }
            ],
        }
        bridge_instance = self.make_bridge(
            tracker_url="https://tracker.example/api/board",
            tracker_public_url="https://tracker.example",
            dashboard_alerts=True,
        )
        bridge_instance.state.set_active_channel("t3")
        bridge_instance.state.set_telegram_offset(3000)
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_one
        ) as fetch:
            self.assertEqual(
                bridge_instance.sync_dashboard(), "created"
            )
        self.assertEqual(fetch.call_count, 1)
        original_cards = bridge_instance.state.card_messages()
        self.assertEqual(
            list(original_cards), ["status", "bounty_approvals"]
        )
        self.assertEqual(len(bridge_instance.telegram.html_sent), 2)
        board_two = {
            "portals": board_one["portals"],
            "bugs": board_one["bugs"]
            + [
                {
                    "id": 2,
                    "title": "SQL injection",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/2",
                }
            ],
        }
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ) as fetch:
            result = bridge_instance.process_update(
                callback_update(
                    3000,
                    attention.CARD_REFRESH_CALLBACK,
                    message_id=original_cards["status"]["message_id"],
                )
            )
        self.assertEqual(result, "callback")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(
            bridge_instance.state.telegram_offset(), 3001
        )
        self.assertEqual(
            bridge_instance.state.active_channel(), "t3"
        )
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(
            bridge_instance.telegram.answered[-1]["text"], "Refreshed"
        )
        updated_cards = bridge_instance.state.card_messages()
        self.assertEqual(
            list(updated_cards), ["status", "bounty_approvals"]
        )
        for key in ("status", "bounty_approvals"):
            self.assertEqual(
                updated_cards[key]["message_id"],
                original_cards[key]["message_id"],
            )
        bounty_edit = next(
            entry
            for entry in bridge_instance.telegram.edits
            if entry["message_id"]
            == original_cards["bounty_approvals"]["message_id"]
        )
        self.assertIn(
            "2 bounty approvals ready", bounty_edit["html"]
        )
        self.assertEqual(
            bounty_edit["reply_markup"]["inline_keyboard"][0][0][
                "text"
            ],
            "Open tracker",
        )
        edited_ids = {
            entry["message_id"]
            for entry in bridge_instance.telegram.edits
        }
        self.assertEqual(
            edited_ids,
            {
                original_cards["status"]["message_id"],
                original_cards["bounty_approvals"]["message_id"],
            },
        )
        callback_log = next(
            entry
            for entry in self.logs
            if entry["event"] == "callback_query"
            and entry.get("action") == "refresh"
        )
        self.assertEqual(callback_log["dashboard_action"], "edited")

    def test_legacy_dashboard_migrates_to_cards_without_alert_burst(self):
        now = self.now_epoch[0]
        self.bridge.state.record_sent_messages(
            [77], sent_at=now - 60
        )
        self.bridge.state.set_dashboard_message(77, "oldhash")
        self.telegram.delete_errors[77] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        attention.upsert_item(
            {
                "id": "new-urgent",
                "category": "Decisions / Blockers",
                "title": "Act now",
                "detail": "Urgent item",
                "severity": "urgent",
                "notify": True,
                "source": "test",
            },
            state_file=self.attention_file,
        )
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        self.assertEqual(
            [entry["message_id"] for entry in self.telegram.delete_attempts],
            [77],
        )
        self.assertNotEqual(
            self.bridge.state.dashboard_state()["message_id"], 77
        )
        cards = self.bridge.state.card_messages()
        self.assertEqual(
            list(cards), ["status", "item:new-urgent"]
        )
        self.assertEqual(len(self.telegram.html_sent), 2)
        self.assertTrue(
            all(
                entry["disable_notification"]
                for entry in self.telegram.html_sent
            )
        )
        self.assertNotIn("attention_alert_sent", self.event_names())
        self.assertIn("dashboard_migrated", self.event_names())
        migrated = next(
            entry
            for entry in self.logs
            if entry["event"] == "dashboard_migrated"
        )
        self.assertEqual(migrated["delete_outcome"], "deleted")
        item = attention.get_item(
            "new-urgent", state_file=self.attention_file
        )
        self.assertTrue(item["alerted_fingerprint"])
        self.assertNotIn(
            77,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        self.assertEqual(self.bridge.sync_dashboard(), "unchanged")
        self.assertNotIn("attention_alert_sent", self.event_names())

    def test_legacy_dashboard_migration_retries_transient_delete(self):
        now = self.now_epoch[0]
        self.bridge.state.record_sent_messages([77], sent_at=now - 60)
        self.bridge.state.set_dashboard_message(77, "oldhash")
        self.telegram.delete_errors[77] = bridge.TelegramError(
            "deleteMessage",
            code=503,
            description="Service Unavailable",
        )
        attention.upsert_item(
            {
                "id": "new-urgent-retry",
                "category": "Decisions / Blockers",
                "title": "Act now",
                "detail": "Urgent item",
                "severity": "urgent",
                "notify": True,
                "source": "test",
            },
            state_file=self.attention_file,
        )
        with self.assertRaises(bridge.TelegramError):
            self.bridge.sync_dashboard()
        self.assertEqual(
            self.bridge.state.dashboard_state()["message_id"], 77
        )
        self.assertIn(
            77,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        self.assertEqual(self.bridge.state.card_messages(), {})
        self.assertEqual(self.telegram.html_sent, [])
        self.assertNotIn("dashboard_migrated", self.event_names())
        self.assertIn("dashboard_migration_retry", self.event_names())

        self.telegram.delete_errors.pop(77, None)
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        self.assertEqual(
            [
                entry["message_id"]
                for entry in self.telegram.delete_attempts
            ],
            [77, 77],
        )
        self.assertNotEqual(
            self.bridge.state.dashboard_state()["message_id"], 77
        )
        self.assertIn("dashboard_migrated", self.event_names())

    def test_clear_deletes_old_cards_and_resends_fresh_set(self):
        self.add_item(
            "portal-login-example",
            category="Logins / Human Gates",
            title="Sign in to Example BBP",
            detail="Session expired",
            url="https://example.com/login",
            severity="urgent",
        )
        self.add_item(
            "notify-card",
            category="Updates",
            title="Deploy notice",
            detail="Check logs for details",
            severity="normal",
        )
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        old_cards = self.bridge.state.card_messages()
        self.assertEqual(len(old_cards), 3)
        old_ids = {
            entry["message_id"] for entry in old_cards.values()
        }
        benign_id = old_cards["item:notify-card"]["message_id"]
        self.telegram.delete_errors[benign_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(4000)
        result = self.bridge.process_update(
            owner_update(4000, "/clear")
        )
        self.assertEqual(result, "cleared")
        self.assertEqual(self.bridge.state.telegram_offset(), 4001)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        attempted = {
            entry["message_id"]
            for entry in self.telegram.delete_attempts
        }
        self.assertTrue(old_ids.issubset(attempted))
        self.assertIn(4001, attempted)
        new_cards = self.bridge.state.card_messages()
        self.assertEqual(
            list(new_cards),
            [
                "status",
                "item:portal-login-example",
                "item:notify-card",
            ],
        )
        new_ids = {
            entry["message_id"] for entry in new_cards.values()
        }
        self.assertTrue(new_ids.isdisjoint(old_ids))
        self.assertEqual(len(self.telegram.html_sent), 6)
        new_sent = self.telegram.html_sent[-3:]
        status_card = new_sent[0]
        self.assertIn("dashboard refreshed", status_card["html"])
        self.assertIn("2 items", status_card["html"])
        self.assertIn(
            "Sign in to Example BBP",
            new_sent[1]["html"],
        )
        self.assertIn(
            "Deploy notice", new_sent[2]["html"]
        )
        self.assertEqual(
            self.bridge.state.dashboard_state()["message_id"],
            status_card["message_id"],
        )
        self.assertEqual(
            self.telegram.pinned[-1]["message_id"],
            status_card["message_id"],
        )
        self.assertEqual(
            {
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            },
            new_ids,
        )
        clear_log = next(
            entry
            for entry in self.logs
            if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["cards_cleared"], 3)
        self.assertEqual(clear_log["missing"], 1)
        self.assertEqual(clear_log["failed"], 0)

    def test_telegram_client_reply_markup_and_answer_callback_query(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=2,
            backoff_base=0,
        )
        calls = []
        markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "Done",
                        "callback_data": "att:d:0123456789abcdef",
                    }
                ]
            ]
        }

        def fake_call(method, payload, timeout=None):
            calls.append((method, dict(payload)))
            if method in {"sendMessage", "editMessageText"}:
                if payload.get("parse_mode") == "HTML":
                    raise bridge.TelegramError(
                        method,
                        code=400,
                        description="Bad Request: can't parse entities",
                    )
                return {
                    "message_id": payload.get("message_id", 11)
                }
            if method == "answerCallbackQuery":
                return True
            if method == "getUpdates":
                return []
            raise AssertionError(method)

        client._call = fake_call
        ids = client.send_html_message(
            "<b>card</b>",
            reply_markup=markup,
            disable_notification=True,
        )
        self.assertEqual(ids, [11])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["parse_mode"], "HTML")
        self.assertEqual(calls[0][1]["reply_markup"], markup)
        self.assertNotIn("parse_mode", calls[1][1])
        self.assertEqual(calls[1][1]["reply_markup"], markup)

        calls.clear()
        result = client.edit_message_text(
            5, "<b>card</b>", reply_markup=markup
        )
        self.assertEqual(result["message_id"], 5)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["reply_markup"], markup)
        self.assertEqual(calls[1][1]["reply_markup"], markup)

        calls.clear()
        self.assertTrue(
            client.answer_callback_query(
                "cbq-1", text="Done — removed"
            )
        )
        self.assertEqual(
            calls,
            [
                (
                    "answerCallbackQuery",
                    {
                        "callback_query_id": "cbq-1",
                        "text": "Done — removed",
                    },
                )
            ],
        )

        calls.clear()
        client.get_updates(offset=5, timeout=0)
        self.assertIn(
            "callback_query", calls[-1][1]["allowed_updates"]
        )

    def test_tracker_timeout_default_and_env_override(self):
        self.assertGreaterEqual(bridge.DEFAULT_TRACKER_TIMEOUT, 15.0)
        self.assertEqual(
            self.bridge.config.tracker_timeout,
            bridge.DEFAULT_TRACKER_TIMEOUT,
        )
        secrets = self.root / "secrets.env"
        secrets.write_text(
            "TELEGRAM_BOT_TOKEN=test-token\n"
            "T3_MCP_TOKEN=test-mcp\n"
            "OWNER_ID=424242\n"
            "T3_MCP_URL=https://example.com/mcp\n"
            "T3_THREAD_ID=thread:test\n",
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {
                "ASSISTANT_SECRETS_FILE": str(secrets),
                "ASSISTANT_STATE_DIR": str(self.root / "cfg-state"),
                "T3_CHAT_BRIDGE_TRACKER_TIMEOUT": "27",
            },
            clear=True,
        ):
            config = bridge.BridgeConfig.from_env()
        self.assertEqual(config.tracker_timeout, 27.0)
        with mock.patch.dict(
            os.environ,
            {
                "ASSISTANT_SECRETS_FILE": str(secrets),
                "ASSISTANT_STATE_DIR": str(self.root / "cfg-state"),
            },
            clear=True,
        ):
            default_config = bridge.BridgeConfig.from_env()
        self.assertEqual(
            default_config.tracker_timeout,
            bridge.DEFAULT_TRACKER_TIMEOUT,
        )

    def test_non_exact_clear_text_is_forwarded(self):
        self.bridge.state.set_telegram_offset(800)
        self.assertEqual(
            self.bridge.process_update(
                owner_update(800, "/clear extra")
            ),
            "forwarded",
        )
        self.assertEqual(
            self.mcp.calls[0][1]["message"], "/clear extra"
        )
        self.assertEqual(self.telegram.delete_attempts, [])

    def test_sent_message_tracking_is_bounded_and_reloaded(self):
        store = bridge.StateStore(self.state_file)
        for message_id in range(
            1, bridge.MAX_TRACKED_SENT_MESSAGES + 25
        ):
            store.record_sent_messages(
                [message_id], sent_at=float(message_id)
            )
        entries = store.sent_messages()
        self.assertEqual(len(entries), bridge.MAX_TRACKED_SENT_MESSAGES)
        self.assertEqual(
            entries[-1]["message_id"],
            bridge.MAX_TRACKED_SENT_MESSAGES + 24,
        )
        reloaded = bridge.StateStore(self.state_file)
        self.assertEqual(
            len(reloaded.sent_messages()),
            bridge.MAX_TRACKED_SENT_MESSAGES,
        )

    def test_telegram_client_edit_fallback_not_modified_and_delete_pin(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=2,
            backoff_base=0,
        )
        calls = []

        def fake_call(method, payload, timeout=None):
            calls.append((method, dict(payload)))
            if method == "editMessageText" and len(calls) == 1:
                raise bridge.TelegramError(
                    method,
                    code=400,
                    description="Bad Request: can't parse entities",
                )
            if method == "editMessageText":
                return {"message_id": 5}
            if method == "sendMessage":
                return {"message_id": 9}
            if method in {"deleteMessage", "pinChatMessage"}:
                return True
            raise AssertionError(method)

        client._call = fake_call
        result = client.edit_message(5, "<b>hi &amp; bye</b>")
        self.assertEqual(result["message_id"], 5)
        self.assertEqual(calls[0][0], "editMessageText")
        self.assertEqual(calls[0][1]["parse_mode"], "HTML")
        self.assertEqual(calls[1][0], "editMessageText")
        self.assertNotIn("parse_mode", calls[1][1])
        self.assertIn("hi & bye", calls[1][1]["text"])

        ids = client.send_html_message(
            "<b>dashboard</b>", disable_notification=True
        )
        self.assertEqual(ids, [9])
        send_call = calls[2]
        self.assertEqual(send_call[0], "sendMessage")
        self.assertEqual(send_call[1]["parse_mode"], "HTML")
        self.assertTrue(send_call[1]["disable_web_page_preview"])
        self.assertTrue(send_call[1]["disable_notification"])

        self.assertTrue(client.delete_message(5))
        self.assertEqual(calls[3][0], "deleteMessage")
        self.assertTrue(
            client.pin_message(5, disable_notification=True)
        )
        self.assertEqual(calls[4][0], "pinChatMessage")
        self.assertTrue(calls[4][1]["disable_notification"])
        self.assertTrue(bridge._is_edit_target_missing(
            bridge.TelegramError(
                "editMessageText",
                code=400,
                description="Bad Request: message can't be edited",
            )
        ))

        def not_modified(method, payload, timeout=None):
            raise bridge.TelegramError(
                method,
                code=400,
                description="Bad Request: message is not modified",
            )

        client._call = not_modified
        result = client.edit_message(5, "<b>same</b>")
        self.assertTrue(result.get("not_modified"))

    def test_exchange_tracking_separates_owner_and_bot_replies_from_cards(self):
        now = self.now_epoch[0]
        self.add_item("thread-track")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards_before = self.bridge.state.card_messages()
        self.assertTrue(cards_before)

        outbox_path = (
            self.attention_file.parent / bridge.OWNER_CARD_OUTBOX_FILE
        )
        outbox_path.parent.mkdir(parents=True, exist_ok=True)
        outbox_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "cards": [
                        {
                            "key": "standalone-card",
                            "html": "<b>Standalone</b>",
                            "status": "pending",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(self.bridge.process_owner_card_outbox(), 1)
        standalone_id = self.telegram.html_sent[-1]["message_id"]

        self.bridge.state.seed_outbound(THREAD_ID, 10)
        self.bridge.state.set_telegram_offset(5000)
        self.assertEqual(
            self.bridge.process_update(owner_update(5000, "hello chief")),
            "forwarded",
        )
        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(11, "reply from chief", item_id="a-11")
                ],
                "nextPosition": 11,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        reply_id = self.telegram._message_id

        exchange = self.bridge.state.exchange_messages()
        self.assertEqual(
            [(entry["message_id"], entry["direction"]) for entry in exchange],
            [(5001, "in"), (reply_id, "out")],
        )
        self.assertTrue(
            all(entry["sent_at"] == now for entry in exchange)
        )
        self.assertEqual(self.bridge.state.card_messages(), cards_before)
        sent_ids = {
            entry["message_id"]
            for entry in self.bridge.state.sent_messages()
        }
        card_ids = {
            entry["message_id"] for entry in cards_before.values()
        }
        self.assertIn(reply_id, sent_ids)
        self.assertIn(standalone_id, sent_ids)
        self.assertTrue(card_ids.issubset(sent_ids))
        self.assertNotIn(
            standalone_id,
            {entry["message_id"] for entry in exchange},
        )
        markup = self.telegram.sent_reply_markups[-1]
        self.assertTrue(markup["reply_markup_last"])
        self.assertEqual(
            markup["reply_markup"],
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "Settle",
                            "callback_data": bridge.CHAT_SETTLE_CALLBACK,
                        }
                    ]
                ]
            },
        )
        self.assertLessEqual(
            len(bridge.CHAT_SETTLE_CALLBACK.encode("utf-8")), 64
        )

    def test_settle_button_placement_single_and_multi_chunk(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=1,
            backoff_base=0,
        )
        payloads = []

        def fake_call(method, payload, timeout=None):
            if method != "sendMessage":
                raise AssertionError(method)
            payloads.append(dict(payload))
            return {"message_id": len(payloads)}

        client._call = fake_call
        markup = self.bridge._settle_button_markup()
        long_text = "\n".join(
            f"line {index}: " + "word " * 20 for index in range(90)
        )
        ids = client.send_message(
            long_text,
            chat_id=OWNER_ID,
            reply_markup=markup,
            reply_markup_last=True,
        )
        self.assertGreaterEqual(len(ids), 2)
        self.assertEqual(len(payloads), len(ids))
        for payload in payloads[:-1]:
            self.assertNotIn("reply_markup", payload)
        self.assertEqual(payloads[-1]["reply_markup"], markup)
        for payload in payloads:
            self.assertEqual(payload["parse_mode"], "HTML")
            self.assertTrue(payload["disable_web_page_preview"])

        payloads.clear()
        ids = client.send_message(
            "short reply",
            chat_id=OWNER_ID,
            reply_markup=markup,
            reply_markup_last=True,
        )
        self.assertEqual(ids, [1])
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["reply_markup"], markup)

    def test_settle_command_intercepted_locally_and_preserves_cards(self):
        now = self.now_epoch[0]
        self.add_item("thread-settle")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards_before = self.bridge.state.card_messages()
        card_ids = {
            entry["message_id"] for entry in cards_before.values()
        }
        self.bridge.state.record_sent_messages([900], sent_at=now - 20)
        self.bridge.state.record_exchange_messages(
            [501, 502], direction="in", sent_at=now - 30
        )
        self.bridge.state.record_exchange_messages(
            [503], direction="out", sent_at=now - 25
        )
        self.bridge.state.record_sent_messages([503], sent_at=now - 25)
        self.bridge.state.record_exchange_messages(
            [504], direction="out", sent_at=now - 49 * 3600
        )
        self.bridge.state.record_sent_messages(
            [504], sent_at=now - 49 * 3600
        )
        self.bridge.state.record_sent_messages([800], sent_at=now - 100)
        self.bridge.state.add_settled_message(
            800, "oldtoken12345678", sent_at=now - 100
        )
        self.telegram.delete_errors[501] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message can't be deleted",
        )
        self.telegram.delete_errors[800] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(5000)

        result = self.bridge.process_update(
            owner_update(5000, "  /settle@Test_Bot  ")
        )
        self.assertEqual(result, "settled")
        self.assertEqual(self.bridge.state.telegram_offset(), 5001)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.exchange_messages(), [])

        attempted = {
            entry["message_id"] for entry in self.telegram.delete_attempts
        }
        deleted = {
            entry["message_id"] for entry in self.telegram.deleted
        }
        for message_id in (501, 502, 503, 5001, 800):
            self.assertIn(message_id, attempted)
        for message_id in (502, 503, 5001):
            self.assertIn(message_id, deleted)
        self.assertNotIn(501, deleted)
        self.assertNotIn(800, deleted)
        self.assertNotIn(504, attempted)
        self.assertTrue(card_ids.isdisjoint(attempted))
        self.assertNotIn(900, attempted)
        self.assertEqual(self.bridge.state.card_messages(), cards_before)

        summary = self.telegram.html_sent[-1]
        self.assertIn("<b>Settled</b> · Cleared 3 messages", summary["html"])
        self.assertIn("2 skipped (>48h/missing)", summary["html"])
        self.assertTrue(summary["disable_notification"])
        dismiss = summary["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(dismiss["text"], "Dismiss")
        self.assertTrue(
            dismiss["callback_data"].startswith(bridge.CHAT_DISMISS_PREFIX)
        )
        self.assertLessEqual(
            len(dismiss["callback_data"].encode("utf-8")), 64
        )
        settled = self.bridge.state.settled_messages()
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["message_id"], summary["message_id"])
        self.assertEqual(
            dismiss["callback_data"],
            f"{bridge.CHAT_DISMISS_PREFIX}{settled[0]['token']}",
        )
        summary_sent_id = {
            entry["message_id"]
            for entry in self.bridge.state.sent_messages()
        }
        self.assertIn(summary["message_id"], summary_sent_id)
        self.assertIn(900, summary_sent_id)
        for message_id in (503, 504, 800):
            self.assertNotIn(message_id, summary_sent_id)
        self.assertTrue(card_ids.issubset(summary_sent_id))
        settle_log = next(
            entry for entry in self.logs if entry["event"] == "settle_command"
        )
        self.assertEqual(settle_log["deleted"], 3)
        self.assertEqual(settle_log["skipped"], 1)
        self.assertEqual(settle_log["missing"], 1)
        self.assertEqual(settle_log["failed"], 0)
        self.assertTrue(settle_log["command_deleted"])

    def test_settle_callback_owner_only_zero_message_and_benign_400(self):
        now = self.now_epoch[0]
        self.add_item("thread-cb-settle")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards_before = self.bridge.state.card_messages()
        card_ids = {
            entry["message_id"] for entry in cards_before.values()
        }
        html_sent_before = len(self.telegram.html_sent)
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(6000)
        empty = self.bridge.process_update(
            callback_update(
                6000, bridge.CHAT_SETTLE_CALLBACK, message_id=701
            )
        )
        self.assertEqual(empty, "callback")
        self.assertEqual(self.bridge.state.telegram_offset(), 6001)
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Nothing to settle"
        )
        self.assertEqual(
            len(self.telegram.html_sent), html_sent_before
        )
        self.assertEqual(self.telegram.delete_attempts, [])
        self.assertEqual(self.bridge.state.settled_messages(), [])
        self.assertEqual(self.bridge.state.card_messages(), cards_before)
        self.assertEqual(self.bridge.state.active_channel(), "t3")

        self.bridge.state.record_exchange_messages(
            [601], direction="in", sent_at=now - 10
        )
        self.bridge.state.record_exchange_messages(
            [602], direction="out", sent_at=now - 5
        )
        self.bridge.state.record_sent_messages([602], sent_at=now - 5)
        self.telegram.delete_errors[601] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message can't be deleted",
        )
        answered_before = len(self.telegram.answered)
        self.assertEqual(
            self.bridge.process_update(
                callback_update(
                    6001,
                    bridge.CHAT_SETTLE_CALLBACK,
                    user_id="999999",
                    message_id=602,
                )
            ),
            "ignored",
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 6002)
        self.assertEqual(
            self.bridge.process_update(
                callback_update(
                    6002,
                    bridge.CHAT_SETTLE_CALLBACK,
                    chat_type="group",
                    chat_id="-100123",
                    message_id=602,
                )
            ),
            "ignored",
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 6003)
        self.assertEqual(
            self.bridge.process_update(
                callback_update(
                    6003,
                    bridge.CHAT_SETTLE_CALLBACK,
                    chat_id="999999",
                    message_id=602,
                )
            ),
            "ignored",
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 6004)
        self.assertEqual(len(self.telegram.answered), answered_before)
        self.assertEqual(len(self.bridge.state.exchange_messages()), 2)
        self.assertEqual(self.mcp.calls, [])

        result = self.bridge.process_update(
            callback_update(
                6004, bridge.CHAT_SETTLE_CALLBACK, message_id=602
            )
        )
        self.assertEqual(result, "callback")
        self.assertEqual(self.bridge.state.telegram_offset(), 6005)
        self.assertEqual(self.telegram.answered[-1]["text"], "Settled")
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.exchange_messages(), [])
        self.assertEqual(self.bridge.state.card_messages(), cards_before)
        attempted_ids = [
            entry["message_id"]
            for entry in self.telegram.delete_attempts
        ]
        self.assertTrue(card_ids.isdisjoint(attempted_ids))
        self.assertEqual(attempted_ids.count(601), 1)
        self.assertEqual(attempted_ids.count(602), 1)
        self.assertNotIn(
            601,
            [entry["message_id"] for entry in self.telegram.deleted],
        )
        self.assertIn(
            602,
            [entry["message_id"] for entry in self.telegram.deleted],
        )
        summary = self.telegram.html_sent[-1]
        self.assertIn("<b>Settled</b> · Cleared 1 message", summary["html"])
        self.assertIn("1 skipped (>48h/missing)", summary["html"])
        settled = self.bridge.state.settled_messages()
        self.assertEqual(len(settled), 1)
        self.assertEqual(
            {
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            },
            card_ids | {summary["message_id"]},
        )
        callback_log = [
            entry
            for entry in self.logs
            if entry["event"] == "callback_query"
            and entry.get("action") == "settle"
            and not entry.get("nothing_to_settle")
        ]
        self.assertEqual(len(callback_log), 1)
        self.assertEqual(callback_log[0]["deleted"], 1)
        self.assertEqual(callback_log[0]["missing"], 1)
        self.assertEqual(callback_log[0]["failed"], 0)

    def test_multiple_settles_consolidate_into_one_settled_message(self):
        now = self.now_epoch[0]
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(6500)
        self.bridge.state.record_exchange_messages(
            [611], direction="in", sent_at=now - 10
        )
        self.assertEqual(
            self.bridge.process_update(owner_update(6500, "/settle")),
            "settled",
        )
        first = self.telegram.html_sent[-1]
        first_settled = self.bridge.state.settled_messages()
        self.assertEqual(len(first_settled), 1)
        self.assertEqual(first_settled[0]["message_id"], first["message_id"])
        first_token = first_settled[0]["token"]
        self.assertIn("Cleared 2 messages", first["html"])

        self.now_epoch[0] = now + 10
        second_now = self.now_epoch[0]
        self.bridge.state.record_exchange_messages(
            [612], direction="in", sent_at=second_now - 5
        )
        self.bridge.state.record_exchange_messages(
            [613], direction="out", sent_at=second_now - 5
        )
        self.bridge.state.record_sent_messages(
            [613], sent_at=second_now - 5
        )
        self.assertEqual(
            self.bridge.process_update(owner_update(6501, "/settle")),
            "settled",
        )
        second = self.telegram.html_sent[-1]
        self.assertNotEqual(second["message_id"], first["message_id"])
        self.assertIn("Cleared 3 messages", second["html"])
        deleted_ids = [
            entry["message_id"] for entry in self.telegram.deleted
        ]
        self.assertIn(first["message_id"], deleted_ids)
        self.assertIn(612, deleted_ids)
        self.assertIn(613, deleted_ids)
        settled = self.bridge.state.settled_messages()
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["message_id"], second["message_id"])
        self.assertNotEqual(settled[0]["token"], first_token)
        sent_ids = [
            entry["message_id"]
            for entry in self.bridge.state.sent_messages()
        ]
        self.assertEqual(sent_ids, [second["message_id"]])
        self.assertNotIn(613, sent_ids)
        reloaded = bridge.StateStore(self.state_file)
        self.assertEqual(
            reloaded.settled_messages()[0]["message_id"],
            second["message_id"],
        )
        self.assertEqual(reloaded.exchange_messages(), [])

    def test_dismiss_settled_callback_owner_only_and_clears_tracking(self):
        now = self.now_epoch[0]
        self.add_item("thread-dismiss-settled")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        cards_before = self.bridge.state.card_messages()
        card_ids = {
            entry["message_id"] for entry in cards_before.values()
        }
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(7000)
        self.bridge.state.record_exchange_messages(
            [621], direction="in", sent_at=now - 10
        )
        self.assertEqual(
            self.bridge.process_update(owner_update(7000, "/settle")),
            "settled",
        )
        summary = self.telegram.html_sent[-1]
        settled = self.bridge.state.settled_messages()
        self.assertEqual(len(settled), 1)
        summary_id = settled[0]["message_id"]
        self.assertEqual(summary_id, summary["message_id"])
        dismiss_data = (
            f"{bridge.CHAT_DISMISS_PREFIX}{settled[0]['token']}"
        )
        self.assertLessEqual(len(dismiss_data.encode("utf-8")), 64)
        answered_before = len(self.telegram.answered)
        delete_attempts_before = len(self.telegram.delete_attempts)

        for update_id, kwargs in (
            (
                7001,
                {
                    "user_id": "999999",
                    "message_id": summary_id,
                },
            ),
            (
                7002,
                {
                    "chat_type": "group",
                    "chat_id": "-100456",
                    "message_id": summary_id,
                },
            ),
            (
                7003,
                {"chat_id": "999999", "message_id": summary_id},
            ),
        ):
            self.assertEqual(
                self.bridge.process_update(
                    callback_update(update_id, dismiss_data, **kwargs)
                ),
                "ignored",
            )
        self.assertEqual(self.bridge.state.telegram_offset(), 7004)
        self.assertEqual(len(self.telegram.answered), answered_before)
        self.assertEqual(len(self.bridge.state.settled_messages()), 1)
        self.assertEqual(self.mcp.calls, [])

        stale = self.bridge.process_update(
            callback_update(
                7004,
                f"{bridge.CHAT_DISMISS_PREFIX}deadbeefdeadbeef",
                message_id=999,
            )
        )
        self.assertEqual(stale, "callback")
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Already dismissed"
        )
        self.assertEqual(self.bridge.state.telegram_offset(), 7005)
        self.assertEqual(len(self.bridge.state.settled_messages()), 1)

        self.telegram.delete_errors[summary_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        result = self.bridge.process_update(
            callback_update(
                7005, dismiss_data, message_id=summary_id
            )
        )
        self.assertEqual(result, "callback")
        self.assertEqual(self.bridge.state.telegram_offset(), 7006)
        self.assertEqual(self.telegram.answered[-1]["text"], "Dismissed")
        self.assertEqual(self.bridge.state.settled_messages(), [])
        self.assertNotIn(
            summary_id,
            [
                entry["message_id"]
                for entry in self.bridge.state.sent_messages()
            ],
        )
        self.assertEqual(self.bridge.state.card_messages(), cards_before)
        dismissed_attempts = {
            entry["message_id"]
            for entry in self.telegram.delete_attempts[
                delete_attempts_before:
            ]
        }
        self.assertEqual(dismissed_attempts, {summary_id})
        self.assertTrue(card_ids.isdisjoint(dismissed_attempts))
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])

        attempts_before_repeat = len(self.telegram.delete_attempts)
        again = self.bridge.process_update(
            callback_update(
                7006, dismiss_data, message_id=summary_id
            )
        )
        self.assertEqual(again, "callback")
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Already dismissed"
        )
        self.assertEqual(
            len(self.telegram.delete_attempts), attempts_before_repeat
        )

    def test_clear_deletes_exchange_and_settled_owner_messages_and_resends_cards(
        self,
    ):
        now = self.now_epoch[0]
        self.add_item("thread-clear-exchange")
        self.assertEqual(self.bridge.sync_dashboard(), "created")
        old_cards = self.bridge.state.card_messages()
        old_card_ids = {
            entry["message_id"] for entry in old_cards.values()
        }
        self.bridge.state.record_exchange_messages(
            [711, 712], direction="in", sent_at=now - 30
        )
        self.bridge.state.record_exchange_messages(
            [713], direction="out", sent_at=now - 20
        )
        self.bridge.state.record_sent_messages([713], sent_at=now - 20)
        self.bridge.state.record_exchange_messages(
            [714], direction="in", sent_at=now - 49 * 3600
        )
        self.bridge.state.record_exchange_messages(
            [715], direction="out", sent_at=now - 10
        )
        self.bridge.state.record_sent_messages([715], sent_at=now - 10)
        self.bridge.state.record_sent_messages([716], sent_at=now - 15)
        self.bridge.state.add_settled_message(
            716, "settledtoken1234", sent_at=now - 15
        )
        self.telegram.delete_errors[711] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message can't be deleted",
        )
        self.bridge.state.set_active_channel("t3")
        self.bridge.state.set_telegram_offset(7100)
        result = self.bridge.process_update(
            owner_update(7100, "/clear")
        )
        self.assertEqual(result, "cleared")
        self.assertEqual(self.bridge.state.telegram_offset(), 7101)
        self.assertEqual(self.bridge.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.exchange_messages(), [])
        self.assertEqual(self.bridge.state.settled_messages(), [])

        attempted = {
            entry["message_id"] for entry in self.telegram.delete_attempts
        }
        deleted = {
            entry["message_id"] for entry in self.telegram.deleted
        }
        self.assertTrue(old_card_ids.issubset(attempted))
        for message_id in (711, 712, 713, 715, 716, 7101):
            self.assertIn(message_id, attempted)
        self.assertNotIn(714, attempted)
        for message_id in (712, 713, 715, 716, 7101):
            self.assertIn(message_id, deleted)
        self.assertNotIn(711, deleted)

        new_cards = self.bridge.state.card_messages()
        self.assertEqual(list(new_cards), ["status", "item:thread-clear-exchange"])
        new_card_ids = {
            entry["message_id"] for entry in new_cards.values()
        }
        self.assertTrue(new_card_ids.isdisjoint(old_card_ids))
        self.assertEqual(
            [entry["message_id"] for entry in self.bridge.state.sent_messages()],
            [new_cards["status"]["message_id"], new_cards["item:thread-clear-exchange"]["message_id"]],
        )
        status_card = self.telegram.html_sent[-2]
        item_card = self.telegram.html_sent[-1]
        self.assertIn("48h", status_card["html"])
        self.assertIn("already deleted or not found", status_card["html"])
        self.assertIn("Waiting on you: Build", item_card["html"])
        clear_log = next(
            entry for entry in self.logs if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["exchange_cleared"], 5)
        self.assertEqual(clear_log["settled_cleared"], 1)
        self.assertEqual(clear_log["skipped"], 1)
        self.assertEqual(clear_log["missing"], 1)
        self.assertEqual(clear_log["failed"], 0)

    def test_legacy_state_load_defaults_exchange_and_settled_empty(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        legacy = {
            "version": 1,
            "telegram_offset": 42,
            "outbound_thread_id": THREAD_ID,
            "outbound_cursor": 7,
            "active_channel": "telegram",
            "sent_messages": [{"message_id": 55, "sent_at": 123.0}],
            "card_messages": {
                "status": {
                    "message_id": 56,
                    "content_hash": "legacyhash",
                    "sent_at": 124.0,
                    "kind": "status",
                }
            },
        }
        self.state_file.write_text(
            json.dumps(legacy), encoding="utf-8"
        )
        store = bridge.StateStore(self.state_file)
        self.assertEqual(store.exchange_messages(), [])
        self.assertEqual(store.settled_messages(), [])
        self.assertEqual(
            [entry["message_id"] for entry in store.sent_messages()],
            [55],
        )
        self.assertEqual(
            store.card_messages()["status"]["message_id"], 56
        )
        self.assertEqual(store.active_channel(), "telegram")

        store.record_exchange_messages(
            [57], direction="in", sent_at=125.0
        )
        store.add_settled_message(
            58, "abcdef0123456789", sent_at=126.0
        )
        reloaded = bridge.StateStore(self.state_file)
        self.assertEqual(
            reloaded.exchange_messages(),
            [{"message_id": 57, "sent_at": 125.0, "direction": "in"}],
        )
        self.assertEqual(
            reloaded.settled_messages(),
            [
                {
                    "message_id": 58,
                    "token": "abcdef0123456789",
                    "sent_at": 126.0,
                }
            ],
        )
        self.assertEqual(
            os.stat(self.state_file).st_mode & 0o777, 0o600
        )

    def test_non_exact_settle_text_is_forwarded(self):
        self.bridge.state.set_telegram_offset(800)
        self.assertEqual(
            self.bridge.process_update(
                owner_update(800, "/settle extra")
            ),
            "forwarded",
        )
        self.assertEqual(
            self.mcp.calls[0][1]["message"], "/settle extra"
        )
        self.assertEqual(self.telegram.delete_attempts, [])
        self.assertEqual(
            [
                (entry["message_id"], entry["direction"])
                for entry in self.bridge.state.exchange_messages()
            ],
            [(801, "in")],
        )

    def event_names(self):
        return [entry["event"] for entry in self.logs]


class OnDemandStatusBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "state" / "t3-chat-bridge.json"
        self.attention_file = self.root / "state" / "attention.json"
        self.health_file = self.root / "health.json"
        self.logs = []
        self.telegram = FakeTelegram()
        self.mcp = FakeMCP()
        self.now_epoch = [1_700_000_000.0]
        self.bridge = self.make_bridge()

    def make_bridge(self, *, state=None, **overrides):
        config_kwargs = {
            "telegram_token": BOT_TOKEN,
            "owner_id": OWNER_ID,
            "mcp_url": "http://127.0.0.1:3773/mcp",
            "mcp_token": MCP_TOKEN,
            "thread_id": THREAD_ID,
            "state_file": self.state_file,
            "attention_file": self.attention_file,
            "health_file": self.health_file,
            "poll_interval": 0.01,
            "long_poll_timeout": 0,
            "max_attempts": 2,
            "backoff_base": 0.0,
            "max_backoff": 0.0,
        }
        config_kwargs.update(overrides)
        config = bridge.BridgeConfig(**config_kwargs)
        return bridge.Bridge(
            config,
            state or bridge.StateStore(self.state_file),
            self.telegram,
            self.mcp,
            clock=lambda: 100.0,
            time_fn=lambda: self.now_epoch[0],
            sleep_fn=lambda _: None,
            log_fn=lambda event, **fields: self.logs.append(
                {"event": event, **fields}
            ),
        )

    def add_item(self, item_id, **fields):
        item = {
            "id": item_id,
            "category": "Decisions / Blockers",
            "title": "Waiting on you: Build",
            "detail": "Thread blocked",
            "severity": "urgent",
            "source": "test",
            "notify": False,
        }
        item.update(fields)
        return attention.upsert_item(
            item, state_file=self.attention_file
        )

    def write_credit_state(self):
        now = datetime.now(timezone.utc)
        state_dir = self.state_file.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        billing_code = "DEMO-BILLING-REFERENCE-0123456789ABCDEF"
        state_payload = {
            "accounts": [
                {
                    "id": "primary",
                    "label": "Primary",
                    "currency": "SGD",
                    "total_remaining": 300.0,
                    "error": None,
                    "billing_account": billing_code,
                    "project": "demo-project",
                    "console_url": (
                        "https://console.cloud.google.com/billing/"
                        f"{billing_code}/credits"
                    ),
                    "credits": [
                        {
                            "display_name": "GCP Free Credit",
                            "remaining": 300.0,
                            "value": 300.0,
                            "currency": "SGD",
                            "end_time": (
                                now + timedelta(days=20)
                            ).isoformat(),
                            "active": True,
                        }
                    ],
                }
            ]
        }
        (state_dir / "gcp-credits.json").write_text(
            json.dumps(state_payload), encoding="utf-8"
        )
        snapshots_payload = {
            "version": 1,
            "samples": [
                {
                    "at": (now - timedelta(days=2)).isoformat(),
                    "account_id": "primary",
                    "currency": "SGD",
                    "total_remaining": 320.0,
                },
                {
                    "at": now.isoformat(),
                    "account_id": "primary",
                    "currency": "SGD",
                    "total_remaining": 300.0,
                },
            ],
        }
        (state_dir / "gcp-credits-snapshots.json").write_text(
            json.dumps(snapshots_payload), encoding="utf-8"
        )

    def event_names(self):
        return [entry["event"] for entry in self.logs]

    def test_dashboard_config_defaults_off_and_env_opt_in(self):
        self.assertFalse(self.bridge.config.dashboard_enabled)
        self.assertFalse(self.bridge.config.dashboard_pin)
        secrets = self.root / "secrets.env"
        secrets.write_text(
            "TELEGRAM_BOT_TOKEN=test-token\n"
            "T3_MCP_TOKEN=test-mcp\n"
            "OWNER_ID=424242\n"
            "T3_MCP_URL=https://example.com/mcp\n"
            "T3_THREAD_ID=thread:test\n",
            encoding="utf-8",
        )
        base_env = {
            "ASSISTANT_SECRETS_FILE": str(secrets),
            "ASSISTANT_STATE_DIR": str(self.root / "cfg-state"),
        }
        with mock.patch.dict(os.environ, base_env, clear=True):
            default_config = bridge.BridgeConfig.from_env()
        self.assertFalse(default_config.dashboard_enabled)
        self.assertFalse(default_config.dashboard_pin)
        with mock.patch.dict(
            os.environ,
            {
                **base_env,
                "T3_BRIDGE_DASHBOARD_ENABLED": "true",
                "T3_BRIDGE_DASHBOARD_PIN": "true",
            },
            clear=True,
        ):
            opted_in = bridge.BridgeConfig.from_env()
        self.assertTrue(opted_in.dashboard_enabled)
        self.assertTrue(opted_in.dashboard_pin)

    def test_startup_cleanup_unpins_deletes_legacy_cards_without_alert_burst(
        self,
    ):
        now = self.now_epoch[0]
        store = bridge.StateStore(self.state_file)
        store.set_active_channel("telegram")
        store.set_telegram_offset(42)
        preserved_ids = [
            2322,
            2323,
            2331,
            2332,
            2333,
            2334,
            2335,
            2336,
            2337,
            2342,
            2343,
            2344,
            2345,
            2346,
        ]
        store.record_sent_messages(
            [2305, 2307, 2308, 2309, *preserved_ids], sent_at=now - 60
        )
        store.set_dashboard_message(2305, "oldhash")
        hash_value = "a" * 64
        store.set_card_message(
            "status",
            message_id=2305,
            content_hash=hash_value,
            sent_at=now - 60,
            kind="status",
        )
        store.set_card_message(
            "bounty_approvals",
            message_id=2307,
            content_hash=hash_value,
            sent_at=now - 60,
            kind="bounty_approvals",
        )
        for item_id, message_id in (
            ("portal-login-google", 2308),
            ("gcp-credits-login-secondary", 2309),
        ):
            store.set_card_message(
                f"item:{item_id}",
                message_id=message_id,
                content_hash=hash_value,
                sent_at=now - 60,
                kind="item",
                item_id=item_id,
            )
        self.add_item("new-urgent", notify=True, severity="urgent")
        self.bridge = self.make_bridge(
            state=bridge.StateStore(self.state_file)
        )
        self.telegram.unpin_errors[2307] = bridge.TelegramError(
            "unpinChatMessage",
            code=400,
            description="Bad Request: message is not pinned",
        )
        self.telegram.delete_errors[2308] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        self.assertEqual(self.bridge.sync_dashboard(), "disabled")
        stop_event = threading.Event()
        self.bridge.run_dashboard(stop_event)
        self.assertEqual(self.telegram.html_sent, [])
        self.assertEqual(self.telegram.pin_attempts, [])
        self.assertEqual(self.telegram.delete_attempts, [])
        self.assertEqual(
            self.bridge.retire_dashboard_on_startup(), "retired"
        )
        self.assertEqual(
            [e["message_id"] for e in self.telegram.unpin_attempts],
            [2305, 2307, 2309, 2308],
        )
        self.assertEqual(
            [e["message_id"] for e in self.telegram.delete_attempts],
            [2305, 2307, 2309, 2308],
        )
        self.assertEqual(
            [e["message_id"] for e in self.telegram.unpinned],
            [2305, 2309, 2308],
        )
        self.assertEqual(
            [e["message_id"] for e in self.telegram.deleted],
            [2305, 2307, 2309],
        )
        retired_logs = {
            entry["message_id"]: entry
            for entry in self.logs
            if entry["event"] == "dashboard_card_retired"
        }
        self.assertEqual(set(retired_logs), {2305, 2307, 2308, 2309})
        self.assertEqual(
            retired_logs[2307]["unpin_outcome"], "already_unpinned"
        )
        self.assertEqual(
            retired_logs[2308]["delete_outcome"], "already_deleted"
        )
        summary = next(
            entry
            for entry in self.logs
            if entry["event"] == "dashboard_retired"
        )
        self.assertEqual(summary["alerts_suppressed"], 1)
        self.assertEqual(self.bridge.state.card_messages(), {})
        self.assertIsNone(
            self.bridge.state.dashboard_state()["message_id"]
        )
        self.assertIsNone(
            self.bridge.state.dashboard_state()["last_hash"]
        )
        self.assertEqual(
            [e["message_id"] for e in self.bridge.state.sent_messages()],
            preserved_ids,
        )
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertEqual(self.telegram.html_sent, [])
        self.assertNotIn("attention_alert_sent", self.event_names())
        self.assertEqual(
            self.bridge.sync_attention_alerts(sync_tracker=False),
            "unchanged",
        )
        self.assertEqual(self.telegram.html_sent, [])
        item = attention.get_item(
            "new-urgent", state_file=self.attention_file
        )
        self.assertEqual(
            item["alerted_fingerprint"],
            attention.item_fingerprint(item),
        )

        self.now_epoch[0] = now + 30
        self.add_item(
            "new-after-retire",
            notify=True,
            severity="urgent",
            title="Genuine new decision",
        )
        self.assertEqual(
            self.bridge.sync_attention_alerts(sync_tracker=False),
            "alerted",
        )
        self.assertEqual(len(self.telegram.html_sent), 1)
        alert = self.telegram.html_sent[0]
        self.assertFalse(alert["disable_notification"])
        self.assertIn("Genuine new decision", alert["html"])
        self.assertIsNone(alert["reply_markup"])
        self.assertEqual(self.bridge.state.active_channel(), "telegram")
        self.assertIn("attention_alert_sent", self.event_names())

        calls_before = len(self.telegram.calls)
        attempts_before = len(self.telegram.delete_attempts)
        unpin_before = len(self.telegram.unpin_attempts)
        self.assertEqual(
            self.bridge.retire_dashboard_on_startup(), "noop"
        )
        self.assertEqual(len(self.telegram.calls), calls_before)
        self.assertEqual(
            len(self.telegram.delete_attempts), attempts_before
        )
        self.assertEqual(
            len(self.telegram.unpin_attempts), unpin_before
        )

    def test_register_bot_commands_registers_and_is_non_fatal(self):
        logs = []
        self.assertTrue(
            bridge.register_bot_commands(
                self.telegram,
                log_fn=lambda event, **fields: logs.append(
                    {"event": event, **fields}
                ),
            )
        )
        expected = [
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
        ]
        self.assertEqual(self.telegram.commands, expected)
        registered = next(
            entry
            for entry in logs
            if entry["event"] == "telegram_commands_registered"
        )
        self.assertEqual(
            registered["commands"],
            ["status", "settle", "clear", "start"],
        )
        serialized = json.dumps(logs)
        self.assertNotIn(BOT_TOKEN, serialized)
        self.assertNotIn(MCP_TOKEN, serialized)
        self.telegram.get_my_commands_result = expected
        self.assertEqual(self.telegram.get_my_commands(), expected)

        self.telegram.set_commands_error = bridge.TelegramError(
            "setMyCommands", code=500, description="temporary failure"
        )
        failed_logs = []
        self.assertFalse(
            bridge.register_bot_commands(
                self.telegram,
                log_fn=lambda event, **fields: failed_logs.append(
                    {"event": event, **fields}
                ),
            )
        )
        error_log = next(
            entry
            for entry in failed_logs
            if entry["event"] == "telegram_commands_error"
        )
        self.assertEqual(error_log["status_code"], 500)
        self.assertNotIn(BOT_TOKEN, json.dumps(failed_logs))

    def test_telegram_client_unpin_and_command_api_methods(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=2,
            backoff_base=0,
        )
        calls = []

        def fake_call(method, payload, timeout=None):
            calls.append((method, dict(payload)))
            if method == "unpinChatMessage":
                return True
            if method == "setMyCommands":
                return True
            if method == "getMyCommands":
                return [dict(entry) for entry in bridge.BOT_COMMANDS]
            raise AssertionError(method)

        client._call = fake_call
        self.assertTrue(client.unpin_chat_message(2305))
        self.assertEqual(
            calls[-1],
            (
                "unpinChatMessage",
                {"chat_id": OWNER_ID, "message_id": 2305},
            ),
        )
        self.assertTrue(client.set_my_commands(list(bridge.BOT_COMMANDS)))
        self.assertEqual(calls[-1][0], "setMyCommands")
        self.assertEqual(
            calls[-1][1]["commands"],
            [dict(entry) for entry in bridge.BOT_COMMANDS],
        )
        self.assertEqual(
            client.get_my_commands(),
            [dict(entry) for entry in bridge.BOT_COMMANDS],
        )
        self.assertEqual(calls[-1][0], "getMyCommands")

    def test_status_command_intercepted_sends_unpinned_cards_and_replaces_batch(
        self,
    ):
        self.write_credit_state()
        b = self.make_bridge(
            tracker_public_url="https://tracker.example"
        )
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(100)
        for suffix, portal in (("1", "Beta"), ("2", "Alpha")):
            attention.upsert_item(
                {
                    "id": f"bounty-approval-{suffix}",
                    "category": "Approvals / Bounty",
                    "title": f"Approval needed: Bounty #{suffix}",
                    "detail": "$100 estimated",
                    "url": f"https://example.com/bounty/{suffix}",
                    "severity": "urgent",
                    "source": "bug_tracker",
                    "notify": False,
                    "portal": portal,
                },
                state_file=self.attention_file,
            )
        attention.upsert_item(
            {
                "id": "portal-login-google",
                "category": "Logins / Human Gates",
                "title": "Sign in to Google BBP",
                "detail": "Session expired",
                "url": "https://tracker.example/portal/google",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": False,
                "portal": "Google BBP",
            },
            state_file=self.attention_file,
        )
        attention.upsert_item(
            {
                "id": "blocker-one",
                "category": "Decisions / Blockers",
                "title": "Waiting on you: Build",
                "detail": "Thread blocked",
                "url": "https://example.com/blocker",
                "severity": "warning",
                "source": "test",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        attention.upsert_item(
            {
                "id": "notify-one",
                "category": "Updates",
                "title": "Deploy notice",
                "detail": "Check logs for details",
                "url": "",
                "severity": "normal",
                "source": "assistant-notify",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        result = b.process_update(
            owner_update(100, "/status@test_bot")
        )
        self.assertEqual(result, "status")
        self.assertEqual(b.state.telegram_offset(), 101)
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.telegram.pinned, [])
        self.assertEqual(self.telegram.pin_attempts, [])
        self.assertEqual(len(self.telegram.html_sent), 5)
        self.assertTrue(
            all(e["disable_notification"] for e in self.telegram.html_sent)
        )
        cards = b.state.card_messages()
        self.assertEqual(
            list(cards),
            [
                "status",
                "bounty_approvals",
                "item:portal-login-google",
                "item:blocker-one",
                "item:notify-one",
            ],
        )
        self.assertIn(101, [e["message_id"] for e in self.telegram.deleted])
        by_id = {
            entry["message_id"]: entry for entry in self.telegram.html_sent
        }
        status_card = by_id[cards["status"]["message_id"]]
        self.assertIn("Needs your attention", status_card["html"])
        self.assertIn("5 items", status_card["html"])
        self.assertIn("GCP Credit Burn", status_card["html"])
        self.assertIn("GCP: SGD 300.00", status_card["html"])
        self.assertEqual(
            status_card["reply_markup"]["inline_keyboard"][0],
            [
                {
                    "text": "Refresh",
                    "callback_data": attention.CARD_REFRESH_CALLBACK,
                }
            ],
        )
        bounty_card = by_id[cards["bounty_approvals"]["message_id"]]
        self.assertEqual(
            bounty_card["html"],
            "<b>2 bounty approvals ready</b>\nAlpha 1 · Beta 1",
        )
        self.assertEqual(
            bounty_card["reply_markup"]["inline_keyboard"][0],
            [
                {
                    "text": "Open tracker",
                    "url": "https://tracker.example",
                }
            ],
        )
        self.assertLessEqual(
            attention.utf16_len(bounty_card["html"]),
            attention.DASHBOARD_MAX_CHARS,
        )
        login_card = by_id[cards["item:portal-login-google"]["message_id"]]
        login_buttons = login_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            login_buttons[0],
            {"text": "Sign in", "url": "https://bughunters.google.com/"},
        )
        self.assertNotEqual(
            login_buttons[0]["url"], "https://tracker.example/portal/google"
        )
        self.assertEqual(login_buttons[1]["text"], "Done")
        self.assertTrue(
            login_buttons[1]["callback_data"].startswith(
                attention.CARD_DISMISS_PREFIX
            )
        )
        self.assertLessEqual(
            attention.callback_data_bytes(login_buttons[1]["callback_data"]),
            64,
        )
        blocker_buttons = by_id[cards["item:blocker-one"]["message_id"]][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            blocker_buttons[0],
            {"text": "Open", "url": "https://example.com/blocker"},
        )
        self.assertEqual(blocker_buttons[1]["text"], "Done")
        notify_buttons = by_id[cards["item:notify-one"]["message_id"]][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            [entry["text"] for entry in notify_buttons], ["Dismiss"]
        )
        sent_ids = {
            entry["message_id"] for entry in b.state.sent_messages()
        }
        self.assertTrue(
            {entry["message_id"] for entry in cards.values()}.issubset(
                sent_ids
            )
        )
        self.assertIsNone(b.state.dashboard_state()["message_id"])
        self.assertIsNone(b.state.dashboard_state()["last_hash"])
        health = json.loads(self.health_file.read_text())
        self.assertEqual(health["dashboard_card_count"], 5)
        self.assertEqual(health["dashboard_item_count"], 5)
        status_log = next(
            entry for entry in self.logs if entry["event"] == "status_command"
        )
        self.assertTrue(status_log["command_deleted"])
        self.assertEqual(status_log["card_count"], 5)
        self.assertEqual(status_log["item_count"], 5)

        old_ids = {entry["message_id"] for entry in cards.values()}
        benign_id = cards["bounty_approvals"]["message_id"]
        self.telegram.delete_errors[benign_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        attention.resolve_item(
            "notify-one", state_file=self.attention_file
        )
        self.assertEqual(
            b.process_update(owner_update(101, "/status")), "status"
        )
        attempted = {
            entry["message_id"]
            for entry in self.telegram.delete_attempts
        }
        self.assertTrue(old_ids.issubset(attempted))
        self.assertIn(102, attempted)
        new_cards = b.state.card_messages()
        new_ids = {entry["message_id"] for entry in new_cards.values()}
        self.assertTrue(new_ids.isdisjoint(old_ids))
        self.assertEqual(len(self.telegram.html_sent), 9)
        self.assertEqual(len(new_cards), 4)
        new_status = next(
            entry
            for entry in self.telegram.html_sent[-4:]
            if "Needs your attention" in entry["html"]
        )
        self.assertIn("4 items", new_status["html"])
        self.assertNotIn(
            "Deploy notice", "".join(
                entry["html"] for entry in self.telegram.html_sent[-4:]
            )
        )
        new_sent_ids = {
            entry["message_id"] for entry in b.state.sent_messages()
        }
        self.assertEqual(new_sent_ids, new_ids)
        second_log = [
            entry
            for entry in self.logs
            if entry["event"] == "status_command"
        ][-1]
        self.assertEqual(second_log["previous_cards_deleted"], 4)
        self.assertEqual(second_log["previous_cards_missing"], 1)
        self.assertEqual(second_log["previous_cards_failed"], 0)
        self.assertTrue(second_log["command_deleted"])
        self.assertEqual(self.telegram.pinned, [])

        attempts_before = len(self.telegram.delete_attempts)
        old_command_date = int(
            self.now_epoch[0] - 49 * 3600
        )
        self.assertEqual(
            b.process_update(
                owner_update(102, "/status", date=old_command_date)
            ),
            "status",
        )
        new_attempts = [
            entry["message_id"]
            for entry in self.telegram.delete_attempts[attempts_before:]
        ]
        self.assertNotIn(103, new_attempts)
        third_log = [
            entry
            for entry in self.logs
            if entry["event"] == "status_command"
        ][-1]
        self.assertTrue(third_log["command_skipped_old"])
        self.assertFalse(third_log["command_deleted"])

    def test_status_zero_items_and_tracker_failure_falls_back_to_cache(
        self,
    ):
        self.write_credit_state()
        b = self.make_bridge(
            tracker_url="https://tracker.example/api/board",
            tracker_public_url="https://tracker.example",
        )
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(150)
        with mock.patch.object(
            attention,
            "fetch_tracker_board",
            return_value={"portals": [], "bugs": []},
        ):
            self.assertEqual(
                b.process_update(owner_update(150, "/status")), "status"
            )
        self.assertEqual(len(self.telegram.html_sent), 1)
        quiet = self.telegram.html_sent[0]
        self.assertIn(attention.QUIET_MESSAGE, quiet["html"])
        self.assertIn("GCP Credit Burn", quiet["html"])
        self.assertIn("GCP: SGD 300.00", quiet["html"])
        self.assertEqual(
            quiet["reply_markup"]["inline_keyboard"][0][0]["text"],
            "Refresh",
        )
        self.assertEqual(self.telegram.pinned, [])

        self.add_item(
            "blocker-cached",
            title="Cached blocker",
            url="https://example.com/cached",
        )
        with mock.patch.object(
            attention,
            "fetch_tracker_board",
            side_effect=RuntimeError("tracker timed out"),
        ) as fetch:
            self.assertEqual(
                b.process_update(owner_update(151, "/status")), "status"
            )
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.kwargs["timeout"], 5.0)
        rendered = "".join(
            entry["html"] for entry in self.telegram.html_sent[-2:]
        )
        self.assertIn("Cached blocker", rendered)
        self.assertIn("1 item", rendered)
        self.assertIn("tracker_sync_error", self.event_names())
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.telegram.pinned, [])

    def test_status_refresh_callback_updates_batch_without_duplicates(self):
        b = self.make_bridge(
            tracker_url="https://tracker.example/api/board",
            tracker_public_url="https://tracker.example",
        )
        self.add_item(
            "blocker-one",
            url="https://example.com/blocker",
        )
        board_one = {
            "portals": [
                {
                    "id": "p1",
                    "name": "DemoPortal",
                    "open": True,
                    "url": "https://portal.example/",
                    "reason": "",
                }
            ],
            "bugs": [
                {
                    "id": 1,
                    "title": "XSS in login",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/1",
                }
            ],
        }
        board_two = {
            "portals": board_one["portals"],
            "bugs": board_one["bugs"]
            + [
                {
                    "id": 2,
                    "title": "SQL injection",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "p1",
                    "verification_url": "https://example.com/verify/2",
                }
            ],
        }
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(200)
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_one
        ) as fetch:
            self.assertEqual(
                b.process_update(owner_update(200, "/status")), "status"
            )
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(self.telegram.html_sent), 3)
        original = b.state.card_messages()
        self.assertEqual(
            list(original),
            ["status", "bounty_approvals", "item:blocker-one"],
        )
        original_ids = {
            key: entry["message_id"] for key, entry in original.items()
        }
        attention.resolve_item(
            "blocker-one", state_file=self.attention_file
        )
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ) as fetch:
            result = b.process_update(
                callback_update(
                    201,
                    attention.CARD_REFRESH_CALLBACK,
                    message_id=original_ids["status"],
                )
            )
        self.assertEqual(result, "callback")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Refreshed"
        )
        self.assertEqual(b.state.telegram_offset(), 202)
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        updated = b.state.card_messages()
        self.assertEqual(list(updated), ["status", "bounty_approvals"])
        self.assertEqual(
            updated["status"]["message_id"], original_ids["status"]
        )
        self.assertEqual(
            updated["bounty_approvals"]["message_id"],
            original_ids["bounty_approvals"],
        )
        self.assertIn(
            original_ids["item:blocker-one"],
            [e["message_id"] for e in self.telegram.deleted],
        )
        status_edits = [
            edit
            for edit in self.telegram.edits
            if edit["message_id"] == original_ids["status"]
        ]
        self.assertTrue(status_edits)
        self.assertIn("2 items", status_edits[-1]["html"])
        bounty_edits = [
            edit
            for edit in self.telegram.edits
            if edit["message_id"]
            == original_ids["bounty_approvals"]
        ]
        self.assertTrue(
            any(
                "2 bounty approvals ready" in edit["html"]
                for edit in bounty_edits
            )
        )
        self.assertEqual(len(self.telegram.html_sent), 3)
        self.assertNotIn(
            original_ids["item:blocker-one"],
            [e["message_id"] for e in b.state.sent_messages()],
        )
        refresh_log = next(
            entry
            for entry in self.logs
            if entry["event"] == "callback_query"
            and entry.get("action") == "refresh"
        )
        self.assertEqual(refresh_log["dashboard_action"], "edited")

        edits_before = len(self.telegram.edits)
        with mock.patch.object(
            attention, "fetch_tracker_board", return_value=board_two
        ) as fetch:
            self.assertEqual(
                b.process_update(
                    callback_update(
                        202,
                        attention.CARD_REFRESH_CALLBACK,
                        message_id=original_ids["status"],
                    )
                ),
                "callback",
            )
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(self.telegram.html_sent), 3)
        self.assertEqual(
            list(b.state.card_messages()), ["status", "bounty_approvals"]
        )
        self.assertEqual(
            len(self.telegram.edits) - edits_before, 1
        )
        self.assertEqual(
            self.telegram.edits[-1]["message_id"],
            original_ids["status"],
        )
        self.assertEqual(self.telegram.pinned, [])

    def test_status_done_callback_deletes_card_updates_status_and_fingerprint(
        self,
    ):
        self.add_item(
            "portal-login-google",
            category="Logins / Human Gates",
            title="Sign in to Google BBP",
            detail="Session expired",
            url="https://tracker.example/portal/google",
            severity="urgent",
            source="bug_tracker",
            portal="Google BBP",
        )
        self.add_item(
            "blocker-one",
            title="Waiting on you: Build",
            url="https://example.com/blocker",
        )
        b = self.make_bridge(
            tracker_public_url="https://tracker.example"
        )
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(300)
        self.assertEqual(
            b.process_update(owner_update(300, "/status")), "status"
        )
        cards = b.state.card_messages()
        self.assertEqual(
            list(cards),
            [
                "status",
                "item:portal-login-google",
                "item:blocker-one",
            ],
        )
        login_message_id = cards["item:portal-login-google"]["message_id"]
        callback_data = attention.item_done_callback_data(
            "portal-login-google"
        )
        result = b.process_update(
            callback_update(
                301,
                callback_data,
                message_id=login_message_id,
            )
        )
        self.assertEqual(result, "callback")
        self.assertEqual(
            self.telegram.answered[-1]["text"], "Done — removed"
        )
        self.assertEqual(b.state.telegram_offset(), 302)
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertIn(
            login_message_id,
            [e["message_id"] for e in self.telegram.deleted],
        )
        self.assertEqual(
            list(b.state.card_messages()),
            ["status", "item:blocker-one"],
        )
        status_edit = next(
            edit
            for edit in reversed(self.telegram.edits)
            if edit["message_id"] == cards["status"]["message_id"]
        )
        self.assertIn("1 item", status_edit["html"])
        dismissal = b.state.dismissals()["portal-login-google"]
        self.assertTrue(dismissal["fingerprint"])
        self.assertTrue(dismissal["item_created_at"])
        self.assertIsNotNone(
            attention.get_item(
                "portal-login-google", state_file=self.attention_file
            )
        )
        self.assertNotIn(
            login_message_id,
            [e["message_id"] for e in b.state.sent_messages()],
        )

        self.assertEqual(
            b.process_update(owner_update(302, "/status")), "status"
        )
        rerun = b.state.card_messages()
        self.assertEqual(
            list(rerun), ["status", "item:blocker-one"]
        )
        rerun_html = "".join(
            entry["html"] for entry in self.telegram.html_sent[-2:]
        )
        self.assertIn("1 item", rerun_html)
        self.assertNotIn("Sign in to Google BBP", rerun_html)
        self.assertIn(
            "portal-login-google", b.state.dismissals()
        )

        attention.upsert_item(
            {
                "id": "portal-login-google",
                "detail": "Session expired again",
            },
            state_file=self.attention_file,
        )
        self.assertEqual(
            b.process_update(owner_update(303, "/status")), "status"
        )
        self.assertNotIn(
            "portal-login-google", b.state.dismissals()
        )
        restored = b.state.card_messages()
        self.assertIn(
            "item:portal-login-google", restored
        )
        restored_html = "".join(
            entry["html"] for entry in self.telegram.html_sent[-3:]
        )
        self.assertIn("Session expired again", restored_html)
        self.assertIn("2 items", restored_html)

    def test_status_dismiss_notify_item_resolves_immediately(self):
        attention.upsert_item(
            {
                "id": "notify-abc123def456",
                "category": "Updates",
                "title": "Deploy notice",
                "detail": "Check logs for details",
                "url": "",
                "severity": "normal",
                "source": "assistant-notify",
                "notify": False,
            },
            state_file=self.attention_file,
        )
        b = self.make_bridge()
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(350)
        self.assertEqual(
            b.process_update(owner_update(350, "/status")), "status"
        )
        card = b.state.card_messages()["item:notify-abc123def456"]
        self.assertEqual(
            b.process_update(
                callback_update(
                    351,
                    attention.item_done_callback_data(
                        "notify-abc123def456"
                    ),
                    message_id=card["message_id"],
                )
            ),
            "callback",
        )
        self.assertIsNone(
            attention.get_item(
                "notify-abc123def456", state_file=self.attention_file
            )
        )
        self.assertEqual(b.state.dismissals(), {})
        self.assertEqual(list(b.state.card_messages()), ["status"])
        self.assertIn("All clear", self.telegram.edits[-1]["html"])

    def test_clear_deletes_status_cards_and_never_resends_cards(self):
        now = self.now_epoch[0]
        self.add_item(
            "portal-login-example",
            category="Logins / Human Gates",
            title="Sign in to Example BBP",
            detail="Session expired",
            url="https://example.com/login",
            severity="urgent",
            source="bug_tracker",
        )
        b = self.make_bridge()
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(400)
        self.assertEqual(
            b.process_update(owner_update(400, "/status")), "status"
        )
        status_card_ids = {
            entry["message_id"]
            for entry in b.state.card_messages().values()
        }
        b.state.record_exchange_messages(
            [501], direction="in", sent_at=now - 30
        )
        b.state.record_exchange_messages(
            [502], direction="out", sent_at=now - 20
        )
        b.state.record_sent_messages([502], sent_at=now - 20)
        b.state.record_sent_messages([503], sent_at=now - 15)
        b.state.add_settled_message(
            503, "settledtoken1234", sent_at=now - 15
        )
        benign_id = next(iter(status_card_ids))
        self.telegram.delete_errors[benign_id] = bridge.TelegramError(
            "deleteMessage",
            code=400,
            description="Bad Request: message to delete not found",
        )
        html_before_clear = len(self.telegram.html_sent)
        self.assertEqual(
            b.process_update(owner_update(401, "/clear")), "cleared"
        )
        attempted = {
            entry["message_id"]
            for entry in self.telegram.delete_attempts
        }
        self.assertTrue(status_card_ids.issubset(attempted))
        for message_id in (501, 502, 503, 402):
            self.assertIn(message_id, attempted)
        self.assertEqual(b.state.card_messages(), {})
        self.assertIsNone(b.state.dashboard_state()["message_id"])
        exchange_ids = {
            entry["message_id"]
            for entry in b.state.exchange_messages()
        }
        self.assertNotIn(501, exchange_ids)
        self.assertNotIn(502, exchange_ids)
        self.assertEqual(b.state.settled_messages(), [])
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(
            len(self.telegram.html_sent), html_before_clear + 1
        )
        notice = self.telegram.html_sent[-1]
        self.assertIn("Cleared", notice["html"])
        self.assertNotIn("dashboard refreshed", notice["html"])
        self.assertNotIn("Needs your attention", notice["html"])
        self.assertNotIn("Refresh", notice["html"])
        self.assertIsNone(notice["reply_markup"])
        self.assertFalse(
            any(
                "Needs your attention" in entry["html"]
                for entry in self.telegram.html_sent[html_before_clear:]
            )
        )
        self.assertTrue(
            all(
                entry["message_id"] == notice["message_id"]
                for entry in b.state.sent_messages()
            )
        )
        clear_log = next(
            entry
            for entry in self.logs
            if entry["event"] == "clear_command"
        )
        self.assertEqual(clear_log["cards_cleared"], 2)
        self.assertEqual(clear_log["exchange_cleared"], 2)
        self.assertEqual(clear_log["settled_cleared"], 1)
        self.assertTrue(clear_log["command_deleted"])

    def test_settle_leaves_active_status_cards_untouched(self):
        now = self.now_epoch[0]
        self.add_item(
            "blocker-settle",
            title="Waiting on you: Build",
            url="https://example.com/blocker",
        )
        b = self.make_bridge()
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(500)
        self.assertEqual(
            b.process_update(owner_update(500, "/status")), "status"
        )
        cards_before = b.state.card_messages()
        card_ids = {
            entry["message_id"] for entry in cards_before.values()
        }
        b.state.record_exchange_messages(
            [601], direction="in", sent_at=now - 20
        )
        b.state.record_exchange_messages(
            [602], direction="out", sent_at=now - 10
        )
        b.state.record_sent_messages([602], sent_at=now - 10)
        self.assertEqual(
            b.process_update(owner_update(501, "/settle")), "settled"
        )
        self.assertEqual(b.state.telegram_offset(), 502)
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(b.state.card_messages(), cards_before)
        attempted = {
            entry["message_id"]
            for entry in self.telegram.delete_attempts
        }
        self.assertTrue(card_ids.isdisjoint(attempted))
        for message_id in (601, 602, 502):
            self.assertIn(message_id, attempted)
        self.assertEqual(b.state.exchange_messages(), [])
        summary = self.telegram.html_sent[-1]
        self.assertIn("<b>Settled</b>", summary["html"])
        sent_ids = {
            entry["message_id"] for entry in b.state.sent_messages()
        }
        self.assertTrue(card_ids.issubset(sent_ids))
        self.assertIn(summary["message_id"], sent_ids)
        self.assertNotIn(601, sent_ids)
        self.assertNotIn(602, sent_ids)
        self.assertNotIn(502, sent_ids)

    def test_status_suppresses_quota_reset_and_proactive_failure_items(self):
        self.add_item(
            "blocker-only",
            title="Real blocker",
            url="https://example.com/real",
        )
        quota = attention.upsert_item(
            {
                "id": "notify-quota-dead",
                "category": "Updates",
                "title": "♻️ Quota reset — provider-a / 5h: 100% → 14.2%",
                "detail": "Next reset: 2027-01-02 09:15 UTC",
                "severity": "normal",
                "source": "assistant-notify",
                "notify": True,
            },
            state_file=self.attention_file,
        )
        self.assertTrue(quota.get("suppressed"))
        proactive = attention.upsert_item(
            {
                "id": "proactive-job-github-issues",
                "category": "Quota / Health Warnings",
                "title": "Proactive job failed: github_issues (HTTP 403)",
                "detail": "raw JSON error body",
                "severity": "urgent",
                "source": "proactive:jobs",
                "notify": True,
            },
            state_file=self.attention_file,
        )
        self.assertTrue(proactive.get("suppressed"))
        b = self.make_bridge()
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(600)
        self.assertEqual(
            b.process_update(owner_update(600, "/status")), "status"
        )
        self.assertEqual(
            list(b.state.card_messages()),
            ["status", "item:blocker-only"],
        )
        rendered = "".join(
            entry["html"] for entry in self.telegram.html_sent
        )
        self.assertIn("1 item", rendered)
        self.assertIn("Real blocker", rendered)
        self.assertNotIn("Quota reset", rendered)
        self.assertNotIn("proactive-job", rendered)
        self.assertNotIn("403", rendered)

    def test_start_disabled_clears_status_cards_and_shows_help(self):
        self.add_item(
            "blocker-start",
            title="Waiting on you: Build",
            url="https://example.com/blocker",
        )
        b = self.make_bridge()
        b.state.set_active_channel("t3")
        b.state.set_telegram_offset(650)
        self.assertEqual(
            b.process_update(owner_update(650, "/status")), "status"
        )
        old_ids = {
            entry["message_id"]
            for entry in b.state.card_messages().values()
        }
        html_before = len(self.telegram.html_sent)
        self.assertEqual(
            b.process_update(owner_update(651, "/start")), "started"
        )
        self.assertEqual(b.state.active_channel(), "t3")
        self.assertEqual(self.mcp.calls, [])
        self.assertTrue(
            old_ids.issubset(
                {
                    entry["message_id"]
                    for entry in self.telegram.deleted
                }
            )
        )
        self.assertEqual(b.state.card_messages(), {})
        self.assertIsNone(b.state.dashboard_state()["message_id"])
        self.assertEqual(self.telegram.pinned, [])
        self.assertEqual(len(self.telegram.html_sent), html_before + 1)
        help_message = self.telegram.html_sent[-1]
        self.assertIn("/status", help_message["html"])
        self.assertIn("/settle", help_message["html"])
        self.assertIn("/clear", help_message["html"])
        self.assertIn("/start", help_message["html"])
        self.assertIsNone(help_message["reply_markup"])
        self.assertEqual(
            self.telegram.answered, []
        )
        start_log = next(
            entry
            for entry in self.logs
            if entry["event"] == "start_command"
        )
        self.assertEqual(start_log["dashboard_action"], "help")

    def test_non_exact_status_text_is_forwarded(self):
        self.bridge.state.set_telegram_offset(700)
        self.assertEqual(
            self.bridge.process_update(
                owner_update(700, "/status extra")
            ),
            "forwarded",
        )
        self.assertEqual(
            self.mcp.calls[0][1]["message"], "/status extra"
        )
        self.assertEqual(self.telegram.delete_attempts, [])
        self.assertEqual(self.telegram.html_sent, [])


if __name__ == "__main__":
    unittest.main()
