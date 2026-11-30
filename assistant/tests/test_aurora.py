import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import aurora_check  # noqa: E402


class AuroraTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.old_state = aurora_check.STATE_DIR
        aurora_check.STATE_DIR = self.root
        self.addCleanup(setattr, aurora_check, "STATE_DIR", self.old_state)
        self.sent = []

    def test_solar_altitude(self):
        equator = aurora_check.solar_altitude(
            0, 0, datetime(2026, 3, 20, 12, tzinfo=timezone.utc)
        )
        self.assertGreater(equator, 80)
        night = aurora_check.solar_altitude(
            62.4722, 6.1495, datetime(2026, 12, 21, 0, tzinfo=timezone.utc)
        )
        self.assertLess(night, -30)

    def test_evaluate(self):
        now = datetime(2026, 11, 30, 22, tzinfo=timezone.utc)
        alert, reason = aurora_check.evaluate(
            kp=5, cloud=10, altitude=-20, now=now, previous_alert=None
        )
        self.assertTrue(alert, reason)
        alert, _ = aurora_check.evaluate(
            kp=5, cloud=80, altitude=-20, now=now, previous_alert=None
        )
        self.assertFalse(alert)
        alert, _ = aurora_check.evaluate(
            kp=5, cloud=10, altitude=10, now=now, previous_alert=None
        )
        self.assertFalse(alert)
        alert, _ = aurora_check.evaluate(
            kp=5,
            cloud=10,
            altitude=-20,
            now=now,
            previous_alert=now - timedelta(minutes=30),
        )
        self.assertFalse(alert)

    def test_run_once_alerts_and_respects_cooldown(self):
        now = datetime(2026, 11, 30, 22, tzinfo=timezone.utc)

        def fetch(url):
            if "met.no" in url:
                return {
                    "properties": {
                        "timeseries": [
                            {"data": {"instant": {"details": {"cloud_area_fraction": 10}}}}
                        ]
                    }
                }
            if "forecast" in url:
                return [{"time_tag": now.isoformat(), "kp": 5}]
            if "noaa-planetary-k-index.json" in url:
                return [{"time_tag": "2026-11-30T21:00:00", "Kp": 5}]
            return {}

        def notify(text, **kwargs):
            self.sent.append((text, kwargs))
            return True

        state = aurora_check.run_once(
            now=now, fetch_json=fetch, notify_fn=notify, dry_run=False
        )
        self.assertTrue(state["alert"], state)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1]["priority"], "urgent")
        self.assertTrue((self.root / "aurora.json").exists())

        state = aurora_check.run_once(
            now=now, fetch_json=fetch, notify_fn=notify, dry_run=False
        )
        self.assertFalse(state["alert"])
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
