import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import watch_run  # noqa: E402

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Big Deal on Camera</title><link>https://shop/camera</link>
<guid>item-1</guid><description>A great discount</description></item>
<item><title>Unrelated</title><link>https://shop/other</link>
<guid>item-2</guid><description>Nothing</description></item>
</channel></rss>
"""

JSON = '{"items":[{"id":"camera","title":"Camera","price":4000,"link":"https://shop/camera"}]}'
HTTP = "current price: 1200 kr"


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.old_state = watch_run.STATE_DIR
        watch_run.STATE_DIR = self.root
        self.addCleanup(setattr, watch_run, "STATE_DIR", self.old_state)
        self.sent = []

    def fetch(self, url, headers=None):
        if "rss" in url:
            return RSS
        if "json" in url:
            return JSON
        return HTTP

    def notify(self, text, **kwargs):
        self.sent.append(text)
        return True

    def test_rss_contains_alerts_once(self):
        spec = {
            "id": "rss-deal",
            "source": {"type": "rss", "url": "https://example/rss"},
            "condition": {"operator": "contains", "value": "deal"},
            "cooldown_minutes": 30,
            "message": "{title} {link}",
        }
        first = watch_run.run_once(
            specs=[spec], fetch_fn=self.fetch, notify_fn=self.notify
        )
        second = watch_run.run_once(
            specs=[spec], fetch_fn=self.fetch, notify_fn=self.notify
        )
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["sent"], 0)
        self.assertIn("Big Deal", self.sent[0])

    def test_json_numeric_condition(self):
        spec = {
            "id": "json-price",
            "source": {"type": "json", "url": "https://example/json"},
            "extract": {"type": "json", "path": "items", "field": "price"},
            "condition": {"operator": "lt", "value": 5000},
            "message": "{title} now {price}",
        }
        result = watch_run.run_once(
            specs=[spec], fetch_fn=self.fetch, notify_fn=self.notify
        )
        self.assertEqual(result["sent"], 1)
        self.assertIn("4000", self.sent[-1])

    def test_http_regex(self):
        spec = {
            "id": "http-price",
            "source": {"type": "http", "url": "https://example/http"},
            "extract": {"type": "regex", "path": r"price:\s*(\d+)"},
            "condition": {"operator": "lt", "value": 1500},
            "message": "Price {value}",
        }
        result = watch_run.run_once(
            specs=[spec], fetch_fn=self.fetch, notify_fn=self.notify
        )
        self.assertEqual(result["sent"], 1)
        self.assertIn("1200", self.sent[-1])


if __name__ == "__main__":
    unittest.main()
