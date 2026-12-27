import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import horizon_news  # noqa: E402
import web  # noqa: E402


DIGEST = """# Horizon Daily - 2026-12-27

> From 22 items, 2 important content pieces were selected

---

**Technology News**
1. [OpenAI \\(BSD\\) news](#item-tech-news-1) ⭐️ 9.0/10
2. [Second headline](https://example.com/second) ⭐️ 8.0/10

---

## Technology News

<a id="item-tech-news-1"></a>
### [OpenAI \\(BSD\\) news](https://example.com/first) ⭐️ 9.0/10

First summary with a <script>alert(1)</script> marker.

---

### [Second headline](https://example.com/second) ⭐️ 8.0/10

Second summary.
"""


class HorizonNewsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.summary_dir = self.root / "summaries"
        self.state_dir = self.root / "state"
        self.summary_dir.mkdir()
        self.now = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)

    def write_digest(self, date="2026-12-27", text=DIGEST):
        path = self.summary_dir / f"horizon-{date}-en.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_parse_digest_extracts_linked_headlines_only(self):
        date, items = horizon_news.parse_digest(DIGEST)
        self.assertEqual(date, "2026-12-27")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0][0], "OpenAI \\(BSD\\) news")
        self.assertEqual(items[0][1], "https://example.com/first")
        self.assertNotIn("#item-tech-news-1", [url for _, url in items])

    def test_build_message_is_one_telegram_message_with_see_more_link(self):
        message = horizon_news.build_message(
            DIGEST,
            more_url="https://telegram.jiaqiz.duckdns.org/news",
        )
        self.assertIn("Horizon Daily — 2026-12-27", message["text"])
        self.assertIn("OpenAI", message["text"])
        self.assertIn("See more...", message["text"])
        self.assertLessEqual(horizon_news.utf16_len(message["text"]), 4000)
        links = [entity for entity in message["entities"] if entity["type"] == "text_link"]
        urls = [entity.get("url") for entity in links]
        self.assertIn("https://example.com/first", urls)
        self.assertIn("https://example.com/second", urls)
        self.assertEqual(urls[-1], "https://telegram.jiaqiz.duckdns.org/news")
        # Entity offsets point at the plain-text slice Telegram will receive.
        for entity in links:
            start = entity["offset"]
            end = start + entity["length"]
            # Offsets are UTF-16; this message is BMP except the em dash/bullet.
            self.assertGreater(end, start)
        self.assertFalse(any(entity["type"] == "text_link" and entity.get("url", "").startswith("#") for entity in links))

    def test_build_message_trims_items_to_telegram_limit_and_keeps_footer(self):
        long_digest = "# Horizon Daily - 2026-12-27\n\n" + "\n".join(
            f"### [Headline number {index} with a fairly long title](https://example.com/{index}) ⭐️ 7.0/10\n"
            for index in range(200)
        )
        message = horizon_news.build_message(
            long_digest,
            more_url="https://telegram.jiaqiz.duckdns.org/news",
        )
        self.assertLessEqual(horizon_news.utf16_len(message["text"]), 4000)
        self.assertGreater(len(message["items"]), 0)
        self.assertLess(len(message["items"]), 200)
        self.assertIn("See more...", message["text"])

    def test_run_once_sends_once_and_records_state(self):
        self.write_digest()
        sent = []

        def fake_send(text, entities):
            sent.append((text, entities))
            return {"message_id": 42}

        result = horizon_news.run_once(
            summary_directory=self.summary_dir,
            state_directory=self.state_dir,
            now=self.now,
            send_fn=fake_send,
        )
        self.assertTrue(result["sent"])
        self.assertEqual(result["date"], "2026-12-27")
        self.assertEqual(result["items"], 2)
        self.assertEqual(result["message_id"], 42)
        self.assertEqual(len(sent), 1)
        state = json.loads(
            (self.state_dir / horizon_news.STATE_FILE).read_text(encoding="utf-8")
        )
        self.assertIn("2026-12-27", state["sent"])
        self.assertEqual(state["sent"]["2026-12-27"]["message_id"], 42)

        second = horizon_news.run_once(
            summary_directory=self.summary_dir,
            state_directory=self.state_dir,
            now=self.now,
            send_fn=fake_send,
        )
        self.assertFalse(second["sent"])
        self.assertEqual(second["reason"], "already sent")
        self.assertEqual(len(sent), 1)

    def test_run_once_skips_missing_and_stale_digests(self):
        result = horizon_news.run_once(
            summary_directory=self.summary_dir,
            state_directory=self.state_dir,
            now=self.now,
            send_fn=lambda *_: self.fail("must not send missing digest"),
        )
        self.assertEqual(result["reason"], "no digest")

        self.write_digest("2026-12-20")
        stale = horizon_news.run_once(
            summary_directory=self.summary_dir,
            state_directory=self.state_dir,
            now=self.now,
            send_fn=lambda *_: self.fail("must not send stale digest"),
        )
        self.assertEqual(stale["reason"], "stale")

    def test_dry_run_does_not_send_or_write_state(self):
        self.write_digest()
        result = horizon_news.run_once(
            summary_directory=self.summary_dir,
            state_directory=self.state_dir,
            now=self.now,
            send_fn=lambda *_: self.fail("must not send in dry run"),
            dry_run=True,
        )
        self.assertEqual(result["reason"], "dry run")
        self.assertIn("OpenAI", result["text"])
        self.assertFalse((self.state_dir / horizon_news.STATE_FILE).exists())

    def test_site_page_renders_latest_digest_and_archive(self):
        self.write_digest()
        self.write_digest(
            "2026-12-26",
            "# Horizon Daily - 2026-12-26\n\n### [Older story](https://example.com/old) ⭐️ 7.0/10\n",
        )
        page = web.render_horizon_news(self.summary_dir)
        self.assertIn("Horizon Daily", page)
        self.assertIn("OpenAI", page)
        self.assertIn("https://example.com/first", page)
        self.assertIn('/news/2026-12-26', page)
        self.assertNotIn("<script>alert(1)</script>", page)

        older = web.render_horizon_news(self.summary_dir, "2026-12-26")
        self.assertIn("Older story", older)
        self.assertNotIn("https://example.com/first", older)


if __name__ == "__main__":
    unittest.main()
