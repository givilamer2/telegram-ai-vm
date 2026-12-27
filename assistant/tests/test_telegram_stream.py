import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import telegram_stream as stream  # noqa: E402
import telegram_stream_proxy as proxy  # noqa: E402


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class EditClassificationTests(unittest.TestCase):
    def test_classifies_final_ui_and_interim_edits(self):
        self.assertIs(
            stream.classify_edit({"text": "partial"}),
            stream.EditKind.INTERIM,
        )
        self.assertIs(
            stream.classify_edit({"text": "**done**", "parse_mode": "HTML"}),
            stream.EditKind.FINAL,
        )
        self.assertIs(
            stream.classify_edit({"text": "pick", "reply_markup": {}}),
            stream.EditKind.UI,
        )
        self.assertIs(
            stream.classify_edit({"text": "plain final"}, final_seen=True),
            stream.EditKind.FINAL,
        )

    def test_unknown_config_fields_and_bad_values_fall_back_to_defaults(self):
        settings = stream.StreamingSettings.from_mapping(
            {
                "enabled": "off",
                "min_interval_seconds": "bad",
                "max_edits": -5,
                "final_retry_attempts": "bad",
            }
        )
        self.assertFalse(settings.enabled)
        self.assertEqual(
            settings.min_interval_seconds, stream.DEFAULT_MIN_INTERVAL_SECONDS
        )
        self.assertEqual(settings.max_edits, 0)
        self.assertEqual(
            settings.final_retry_attempts, stream.DEFAULT_FINAL_RETRY_ATTEMPTS
        )

    def test_missing_or_invalid_config_file_means_enabled_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stream.json"
            self.assertTrue(stream.load_settings(path).enabled)
            path.write_text("{not json", encoding="utf-8")
            self.assertTrue(stream.load_settings(path).enabled)
            path.write_text(json.dumps({"enabled": False}), encoding="utf-8")
            self.assertFalse(stream.load_settings(path).enabled)


class StreamingThrottleTests(unittest.TestCase):
    def test_throttles_interim_edits_per_chat_but_always_allows_final(self):
        clock = FakeClock()
        controller = stream.StreamingEditController(
            stream.StreamingSettings(min_interval_seconds=1.5, max_edits=20),
            clock=clock,
        )
        self.assertTrue(controller.decide(1, 10, final=False).forward)
        clock.advance(0.5)
        blocked = controller.decide(1, 10, final=False)
        self.assertFalse(blocked.forward)
        self.assertEqual(blocked.reason, "throttle")

        # Another message in the same chat shares the per-chat throttle.
        blocked = controller.decide(1, 11, final=False)
        self.assertFalse(blocked.forward)

        clock.advance(1.0)
        self.assertTrue(controller.decide(1, 10, final=False).forward)
        self.assertTrue(controller.decide(1, 10, final=True).forward)

    def test_edit_cap_suppresses_interim_but_final_still_carries_full_text(self):
        clock = FakeClock()
        settings = stream.StreamingSettings(min_interval_seconds=1.5, max_edits=3)
        controller = stream.StreamingEditController(settings, clock=clock)
        for _ in range(3):
            self.assertTrue(controller.decide(1, 10, final=False).forward)
            clock.advance(2)
        capped = controller.decide(1, 10, final=False)
        self.assertFalse(capped.forward)
        self.assertEqual(capped.reason, "edit-cap")

        final = controller.decide(1, 10, final=True)
        self.assertTrue(final.forward)
        self.assertEqual(final.reason, "final")

    def test_final_reasoning_survives_cap_and_rate_limit(self):
        clock = FakeClock()
        settings = stream.StreamingSettings(min_interval_seconds=1.5, max_edits=1)
        controller = stream.StreamingEditController(settings, clock=clock)
        self.assertTrue(controller.decide(1, 10, final=False).forward)
        controller.record_rate_limit(1, 10, retry_after=10)
        self.assertEqual(
            controller.decide(1, 10, final=False).reason, "rate-limited"
        )
        final = controller.decide(1, 10, final=True)
        self.assertTrue(final.forward)
        self.assertEqual(final.wait_seconds, 10)
        self.assertTrue(controller.final_seen(1, 10))

        # ZeroClaw retries a failed HTML final edit without parse_mode. That
        # plain edit is still final and must bypass throttle and edit caps.
        retry = controller.decide(1, 10, final=True)
        self.assertTrue(retry.forward)
        self.assertEqual(retry.reason, "final")

    def test_429_cooldown_expires_after_retry_after(self):
        clock = FakeClock()
        settings = stream.StreamingSettings(min_interval_seconds=1.5, max_edits=20)
        controller = stream.StreamingEditController(settings, clock=clock)
        self.assertTrue(controller.decide(1, 10, final=False).forward)
        clock.advance(2)
        self.assertTrue(controller.decide(1, 11, final=False).forward)
        controller.record_rate_limit(1, 11, retry_after=2)
        clock.advance(1)
        self.assertEqual(
            controller.decide(1, 11, final=False).reason, "rate-limited"
        )
        clock.advance(1)
        self.assertTrue(controller.decide(1, 11, final=False).forward)

    def test_disabled_setting_forwards_every_edit_without_consuming_cap(self):
        clock = FakeClock()
        settings = stream.StreamingSettings(
            enabled=False, min_interval_seconds=100, max_edits=0
        )
        controller = stream.StreamingEditController(settings, clock=clock)
        for _ in range(5):
            self.assertTrue(controller.decide(1, 10, final=False).forward)


class ProxyHelperTests(unittest.TestCase):
    def test_retry_after_is_read_from_telegram_error(self):
        body = b'{"ok":false,"parameters":{"retry_after":7}}'
        self.assertEqual(proxy.retry_after_seconds(body), 7)
        self.assertIsNone(proxy.retry_after_seconds(b'{"ok":false}'))

    def test_paths_hide_the_bot_token(self):
        self.assertEqual(
            proxy.safe_path("/bot123:secret/editMessageText"),
            "/bot<token>/editMessageText",
        )
        self.assertEqual(
            proxy.safe_path("/file/bot123:secret/photos/file.jpg"),
            "/file/bot<token>/photos/file.jpg",
        )


class ConfigTemplateTests(unittest.TestCase):
    def test_template_disables_inbound_telegram_listener(self):
        template = (
            Path(__file__).resolve().parents[1]
            / "config"
            / "config.toml.template"
        ).read_text(encoding="utf-8")
        self.assertIn("[channels.telegram.home]\nenabled = false", template)
        self.assertNotIn("stream_mode = \"partial\"", template)
        self.assertNotIn("127.0.0.1:8082", template)


if __name__ == "__main__":
    unittest.main()
