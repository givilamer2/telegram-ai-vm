import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import t3_chat_bridge as bridge  # noqa: E402


class FakeTelegram:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []
        self.next_id = 500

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
        if self.fail:
            raise bridge.TelegramError(
                "sendMessage", code=400, description="bad request"
            )
        self.next_id += 1
        self.calls.append(
            {
                "html": html_text,
                "chat_id": chat_id,
                "disable_notification": disable_notification,
                "disable_web_page_preview": disable_web_page_preview,
                "reply_markup": reply_markup,
            }
        )
        if status_out is not None:
            status_out["http_status"] = 200
            status_out["ok"] = True
        return [self.next_id]


class OwnerCardOutboxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_file = self.root / "t3-chat-bridge.json"
        self.outbox_file = self.root / bridge.OWNER_CARD_OUTBOX_FILE
        self.config = bridge.BridgeConfig(
            telegram_token="test-token",
            owner_id="12345",
            mcp_url="http://127.0.0.1:1",
            mcp_token="test-mcp-token",
            thread_id="thread:test",
            state_file=self.state_file,
            health_file=self.root / "health.json",
            attention_file=self.root / "attention.json",
        )

    def make_bridge(self, telegram, logs=None):
        state = bridge.StateStore(self.state_file)
        return bridge.Bridge(
            self.config,
            state,
            telegram,
            None,
            log_fn=(lambda event, **fields: logs.append((event, fields)))
            if logs is not None
            else (lambda *args, **kwargs: None),
        )

    def test_sends_queued_cards_tracks_sent_messages_and_dedupes(self):
        cards = [
            {
                "key": "card-alpha",
                "html": "<b>Alpha</b>\n• line one",
                "reply_markup": {
                    "inline_keyboard": [
                        [{"text": "Open", "url": "https://example.com/"}]
                    ]
                },
                "status": "pending",
            },
            {
                "key": "card-beta",
                "html": "<b>Beta</b>",
                "reply_markup": None,
                "status": "pending",
            },
        ]
        bridge.atomic_write_json(
            self.outbox_file, {"version": 1, "cards": cards}
        )
        telegram = FakeTelegram()
        logs = []
        b = self.make_bridge(telegram, logs)
        self.assertEqual(b.process_owner_card_outbox(), 2)
        self.assertEqual(len(telegram.calls), 2)
        self.assertEqual(telegram.calls[0]["chat_id"], "12345")
        self.assertTrue(telegram.calls[0]["disable_web_page_preview"])
        self.assertEqual(
            telegram.calls[0]["reply_markup"],
            {
                "inline_keyboard": [
                    [{"text": "Open", "url": "https://example.com/"}]
                ]
            },
        )
        self.assertEqual(telegram.calls[1]["html"], "<b>Beta</b>")
        sent_ids = [
            entry["message_id"] for entry in b.state.sent_messages()
        ]
        self.assertEqual(sent_ids, [501, 502])
        persisted = json.loads(
            self.outbox_file.read_text(encoding="utf-8")
        )
        for entry, expected_id in zip(persisted["cards"], (501, 502)):
            self.assertEqual(entry["status"], "sent")
            self.assertEqual(entry["message_id"], expected_id)
            self.assertEqual(entry["http_status"], 200)
            self.assertTrue(entry["ok"])
        sent_logs = [
            fields for event, fields in logs if event == "owner_card_sent"
        ]
        self.assertEqual(len(sent_logs), 2)
        self.assertEqual(sent_logs[0]["http_status"], 200)
        self.assertTrue(sent_logs[0]["ok"])
        self.assertEqual(sent_logs[0]["message_id"], 501)
        logged_text = json.dumps(logs)
        self.assertNotIn("<b>Alpha</b>", logged_text)
        self.assertNotIn("test-token", logged_text)
        # A second poll must not resend already-sent cards.
        self.assertEqual(b.process_owner_card_outbox(), 0)
        self.assertEqual(len(telegram.calls), 2)

    def test_failed_send_is_marked_failed_and_not_tracked(self):
        bridge.atomic_write_json(
            self.outbox_file,
            {
                "version": 1,
                "cards": [
                    {
                        "key": "card-failing",
                        "html": "<b>Oops</b>",
                        "status": "pending",
                    }
                ],
            },
        )
        telegram = FakeTelegram(fail=True)
        logs = []
        b = self.make_bridge(telegram, logs)
        self.assertEqual(b.process_owner_card_outbox(), 0)
        self.assertEqual(b.state.sent_messages(), [])
        persisted = json.loads(
            self.outbox_file.read_text(encoding="utf-8")
        )
        self.assertEqual(persisted["cards"][0]["status"], "failed")
        self.assertEqual(persisted["cards"][0]["last_status_code"], 400)
        self.assertTrue(
            any(event == "owner_card_error" for event, _ in logs)
        )


if __name__ == "__main__":
    unittest.main()
