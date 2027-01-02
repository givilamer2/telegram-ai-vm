import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import t3_sentinel  # noqa: E402


class SentinelTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.old_state = t3_sentinel.STATE_DIR
        t3_sentinel.STATE_DIR = self.root
        self.addCleanup(setattr, t3_sentinel, "STATE_DIR", self.old_state)
        self.db = t3_sentinel.open_db(self.root / "sentinel.db")
        self.addCleanup(self.db.close)
        self.sent = []
        self.acked = []
        self.threads = [
            {
                "threadId": "00000000-0000-0000-0000-000000000001",
                "title": "Build the thing",
                "link": "https://t3/thread/1",
                "status": "completed",
                "latestRunId": "run-1",
                "updatedAt": "2026-01-01T10:00:00Z",
                "blockedOnThreadWait": False,
            }
        ]
        self.outbox = []

    def query(self, verb):
        if verb == "threads":
            return self.threads
        if verb.startswith("thread "):
            return {
                "thread": self.threads[0],
                "messages": [{"role": "assistant", "text": "All done and tested."}],
            }
        if verb == "outbox":
            return self.outbox
        if verb.startswith("outbox-ack "):
            self.acked.append(verb)
            return {"ok": True}
        raise AssertionError(verb)

    def notify(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return True

    def test_baseline_then_waiting_then_completed(self):
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=True,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 0)
        self.assertTrue((self.root / "t3.json").exists())

        self.threads[0]["status"] = "waiting"
        self.threads[0]["updatedAt"] = "2026-01-01T10:05:00Z"
        self.threads[0]["blockedOnThreadWait"] = True
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 1)
        self.assertIn("waiting", self.sent[-1][0])
        self.assertEqual(self.sent[-1][1]["priority"], "urgent")

        self.threads[0]["status"] = "completed"
        self.threads[0]["blockedOnThreadWait"] = False
        self.threads[0]["updatedAt"] = "2026-01-01T10:10:00Z"
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Done", self.sent[0][0])

    def test_metadata_update_does_not_renotify_completed_run(self):
        self.threads[0]["status"] = "waiting"
        self.threads[0]["updatedAt"] = "2026-01-01T10:00:00Z"
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 1)

        # Opening or editing the thread changes updatedAt, not the run: no spam.
        self.threads[0]["updatedAt"] = "2026-01-01T11:00:00Z"
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 0)

        # A genuinely new run is a new waiting state and should notify once.
        self.threads[0]["latestRunId"] = "run-2"
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=True,
        )
        self.assertEqual(stats["notified"], 1)

    def test_thread_notifications_are_disabled_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T3_THREAD_NOTIFICATIONS", None)
            stats = t3_sentinel.run_once(
                db=self.db, query_fn=self.query, notify_fn=self.notify, baseline=False
            )
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.sent, [])
        snapshot = json.loads((self.root / "t3.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["threads"][0]["threadId"], self.threads[0]["threadId"])
        self.assertEqual(snapshot["stats"]["seen"], 1)
        self.assertEqual(snapshot["stats"]["notified"], 0)

    def test_disabled_thread_updates_still_forward_outbox(self):
        self.outbox = [{"name": "finding.json", "payload": {"text": "New bug found"}}]
        stats = t3_sentinel.run_once(
            db=self.db,
            query_fn=self.query,
            notify_fn=self.notify,
            baseline=False,
            thread_notifications=False,
        )
        self.assertEqual(stats["notified"], 1)
        self.assertEqual(self.sent[0][0], "New bug found")
        self.assertEqual(self.acked, ["outbox-ack finding.json"])

    def test_outbox_is_acked_after_send(self):
        self.outbox = [
            {
                "name": "result.json",
                "payload": {"title": "Watch result", "text": "Price dropped"},
            }
        ]
        stats = t3_sentinel.run_once(
            db=self.db, query_fn=self.query, notify_fn=self.notify, baseline=True
        )
        self.assertEqual(stats["notified"], 1)
        self.assertEqual(self.acked, ["outbox-ack result.json"])

    def test_custom_thread_link_is_removed(self):
        thread = dict(
            self.threads[0],
            link="t3-thread://v2/project/00000000-0000-0000-0000-000000000001",
        )
        text = t3_sentinel.format_thread(thread, "All done.", 0)
        self.assertNotIn("t3-thread://", text)
        self.assertIn("Build the thing", text)
        self.assertIn("**Done**", text)

    def test_failed_send_does_not_ack(self):
        self.outbox = [{"name": "result.json", "payload": {"text": "x"}}]

        def fail(text, **kwargs):
            return False

        stats = t3_sentinel.run_once(
            db=self.db, query_fn=self.query, notify_fn=fail, baseline=True
        )
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(self.acked, [])


if __name__ == "__main__":
    unittest.main()
