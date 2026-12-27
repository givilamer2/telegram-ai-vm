import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import telegram_reactions as reactions  # noqa: E402


def inbound(message_id, **attributes):
    return {
        "event": {"action": "inbound"},
        "attributes": {"message_id": message_id, **attributes},
    }


class TelegramReactionTests(unittest.TestCase):
    def test_reaction_target_reads_telegram_message_id(self):
        self.assertEqual(
            reactions.reaction_target(inbound("telegram_-100200300_42")),
            ("-100200300", 42),
        )
        self.assertEqual(
            reactions.reaction_target(inbound("telegram_123456_7")),
            ("123456", 7),
        )

    def test_reaction_target_skips_non_inbound_passive_and_foreign_ids(self):
        self.assertIsNone(
            reactions.reaction_target(
                {"event": {"action": "outbound"}, "attributes": {"message_id": "telegram_1_2"}}
            )
        )
        self.assertIsNone(reactions.reaction_target(inbound("telegram_1_2", passive_context=True)))
        self.assertIsNone(reactions.reaction_target(inbound("slack_1_2")))
        self.assertIsNone(reactions.reaction_target(inbound("telegram_model_picker_uuid")))
        self.assertIsNone(reactions.reaction_target({"event": {"action": "inbound"}}))

    def test_reaction_body_shape(self):
        self.assertEqual(
            reactions.reaction_body("-100200300", 42, "👍"),
            {
                "chat_id": "-100200300",
                "message_id": 42,
                "reaction": [{"type": "emoji", "emoji": "👍"}],
            },
        )

    def test_handle_event_posts_once_for_a_target(self):
        calls = []

        def sender(token, body, **kwargs):
            calls.append((token, body, kwargs))

        event = inbound("telegram_-100200300_42")
        self.assertTrue(
            reactions.handle_event(
                event,
                bot_token="token",
                emoji_picker=lambda: "👍",
                sender=sender,
            )
        )
        self.assertEqual(len(calls), 1)
        token, body, kwargs = calls[0]
        self.assertEqual(token, "token")
        self.assertEqual(body["message_id"], 42)
        self.assertEqual(body["reaction"][0]["emoji"], "👍")
        self.assertEqual(kwargs["api_base"], reactions.DEFAULT_API_BASE)
        self.assertFalse(
            reactions.handle_event(
                inbound("telegram_-100200300_42", passive_context=True),
                bot_token="token",
                sender=sender,
            )
        )
        self.assertEqual(len(calls), 1)

    def test_emoji_pool_matches_zeroclaw(self):
        self.assertEqual(reactions.ACK_EMOJI_POOL, ("⚡️", "👌", "👀", "🔥", "👍"))
        self.assertIn(reactions.choose_emoji(), reactions.ACK_EMOJI_POOL)

    def test_config_template_has_no_inbound_ack_reactions(self):
        template = Path(__file__).resolve().parents[1] / "config" / "config.toml.template"
        text = template.read_text(encoding="utf-8")
        self.assertNotIn("ack_reactions = false", text)
        self.assertIn("[channels.telegram.home]\nenabled = false", text)


if __name__ == "__main__":
    unittest.main()
