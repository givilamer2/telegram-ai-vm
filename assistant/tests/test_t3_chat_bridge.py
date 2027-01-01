import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import assistant_common  # noqa: E402
import t3_chat_bridge as bridge  # noqa: E402


OWNER_ID = "424242"
THREAD_ID = "mcp:launch:test-thread"
BOT_TOKEN = "bot-token-for-tests"
MCP_TOKEN = "mcp-token-for-tests"


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.calls = []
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
        self.updates = []

    def get_me(self):
        self.calls.append(("getMe",))
        return self.get_me_result

    def get_webhook_info(self):
        self.calls.append(("getWebhookInfo",))
        return self.webhook_info

    def get_updates(self, *, offset, timeout, allowed_updates=("message",)):
        self.calls.append(("getUpdates", offset, timeout))
        return list(self.updates)

    def send_message(self, text, *, chat_id=None):
        self.sent.append((str(chat_id), text))
        self.calls.append(("sendMessage", str(chat_id), text))
        if self.send_error is not None:
            error = self.send_error
            if self.send_error_once:
                self.send_error = None
            raise error
        return [len(self.sent)]


class FakeMCP:
    def __init__(self):
        self.calls = []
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


def owner_update(update_id, text, *, chat_type="private", user_id=OWNER_ID):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id + 1,
            "from": {"id": int(user_id), "is_bot": False},
            "chat": {"id": int(user_id), "type": chat_type},
            "text": text,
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
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 42
        )
        seed_call = self.mcp.calls[0]
        self.assertEqual(seed_call[0], "t3_thread_read")
        self.assertEqual(seed_call[1]["view"], "activity")
        self.assertEqual(seed_call[1]["limit"], 1)
        poll_call = self.mcp.calls[1]
        self.assertEqual(poll_call[1]["view"], "messages")
        self.assertEqual(poll_call[1]["afterPosition"], 42)
        self.assertIn("outbound_cursor_seeded", self.event_names())

        self.mcp.message_pages.append(
            {
                "items": [
                    assistant_item(43, "new reply after seed", item_id="new-1")
                ],
                "nextPosition": 43,
                "hasMore": False,
            }
        )
        self.assertEqual(self.bridge.poll_outbound_once(), 1)
        self.assertEqual(
            self.telegram.sent, [(OWNER_ID, "new reply after seed")]
        )
        self.assertEqual(
            self.bridge.state.outbound_cursor(THREAD_ID), 43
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

    def test_telegram_send_chunks_and_falls_back_from_entities(self):
        client = bridge.TelegramClient(
            BOT_TOKEN,
            owner_id=OWNER_ID,
            sleep_fn=lambda _: None,
            max_attempts=2,
            backoff_base=0,
        )
        payloads = []
        successful_payloads = []
        entity_failure = {"done": False}

        def fake_call(method, payload, timeout=None):
            payloads.append((method, dict(payload)))
            if (
                "entities" in payload
                and not entity_failure["done"]
            ):
                entity_failure["done"] = True
                raise bridge.TelegramError(
                    "sendMessage", code=400, description="bad entities"
                )
            successful_payloads.append((method, dict(payload)))
            return {"message_id": len(payloads)}

        client._call = fake_call
        text = ("line one\n" * 600) + "tail"
        with mock.patch.object(
            bridge,
            "render_telegram_markdown",
            return_value=(
                text,
                [{"type": "bold", "offset": 0, "length": 8}],
            ),
        ):
            ids = client.send_message(text)
        self.assertGreater(len(ids), 1)
        self.assertEqual(len(payloads), len(ids) + 1)
        self.assertEqual(payloads[0][1].get("entities")[0]["length"], 8)
        self.assertNotIn("entities", payloads[1][1])
        for _, payload in payloads:
            self.assertLessEqual(
                bridge.utf16_len(payload["text"]), 4096
            )
            self.assertEqual(payload["chat_id"], OWNER_ID)
        joined = "".join(
            payload["text"] for _, payload in successful_payloads
        )
        self.assertEqual(joined, text)

    def test_entity_offsets_are_remapped_across_chunks(self):
        text = ("x" * 18) + " " + ("y" * 18)
        chunks = bridge.split_telegram_message(
            text,
            [{"type": "bold", "offset": 17, "length": 5}],
            limit=20,
        )
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][0], ("x" * 18) + " ")
        self.assertEqual(chunks[1][0], "y" * 18)
        self.assertEqual(
            chunks[0][1][0]["offset"],
            17,
        )
        self.assertEqual(chunks[0][1][0]["length"], 2)
        self.assertEqual(chunks[1][1][0]["offset"], 0)
        self.assertEqual(chunks[1][1][0]["length"], 3)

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
        self.mcp.message_pages.extend(
            [
                {
                    "items": [
                        {
                            "position": 11,
                            "itemId": "u-11",
                            "type": "user_message",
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
        owner_media = {
            "update_id": 400,
            "message": {
                "from": {"id": int(OWNER_ID), "is_bot": False},
                "chat": {"id": int(OWNER_ID), "type": "private"},
                "voice": {"file_id": "voice-file"},
            },
        }
        self.assertEqual(
            self.bridge.process_update(owner_media), "media_notice"
        )
        self.assertEqual(
            self.telegram.sent,
            [(OWNER_ID, bridge.MEDIA_NOTICE)],
        )
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.telegram_offset(), 401)

        other_media = {
            "update_id": 401,
            "message": {
                "from": {"id": 999, "is_bot": False},
                "chat": {"id": 999, "type": "private"},
                "photo": [{"file_id": "photo-file"}],
            },
        }
        self.assertEqual(
            self.bridge.process_update(other_media), "ignored"
        )
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(self.bridge.state.telegram_offset(), 402)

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


if __name__ == "__main__":
    unittest.main()
