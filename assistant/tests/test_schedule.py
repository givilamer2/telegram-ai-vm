import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import proactive  # noqa: E402
import schedule_store  # noqa: E402


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_defaults_to_enabled_and_persists_toggle(self):
        self.assertTrue(schedule_store.job_enabled("aurora", self.root))
        data = schedule_store.set_job_enabled(
            "aurora", False, updated_by="givilamer2@gmail.com", state_dir=self.root
        )
        self.assertFalse(data["jobs"]["aurora"]["enabled"])
        self.assertEqual(data["jobs"]["aurora"]["updated_by"], "givilamer2@gmail.com")
        self.assertFalse(schedule_store.job_enabled("aurora", self.root))
        self.assertTrue(schedule_store.job_enabled("sentinel", self.root))
        saved = json.loads((self.root / "schedule.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["jobs"]["aurora"]["enabled"])
        schedule_store.set_job_enabled("aurora", True, state_dir=self.root)
        self.assertTrue(schedule_store.job_enabled("aurora", self.root))

    def test_rejects_empty_job_id(self):
        with self.assertRaises(ValueError):
            schedule_store.set_job_enabled("", False, state_dir=self.root)

    def test_once_skips_disabled_jobs(self):
        schedule_store.set_job_enabled("fake", False, state_dir=self.root)
        calls = []
        with mock.patch.object(proactive, "JOBS", [("fake", 60)]), \
             mock.patch.object(proactive, "STATE_DIR", self.root), \
             mock.patch.object(proactive, "run_job", side_effect=lambda name, **kw: calls.append(name) or {"ok": True}), \
             mock.patch.object(schedule_store, "STATE_DIR", self.root):
            rc = proactive.main(["--once"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
