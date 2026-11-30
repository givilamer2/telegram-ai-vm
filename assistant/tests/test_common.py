import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import assistant_common as common  # noqa: E402


class CommonTests(unittest.TestCase):
    def test_env_file_and_quotes(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "secrets.env"
            path.write_text(
                "# comment\nexport A=1\nB='two words'\nC=\"three\"\nEMPTY=''\n",
                encoding="utf-8",
            )
            values = common.load_env_file(path)
        self.assertEqual(values["A"], "1")
        self.assertEqual(values["B"], "two words")
        self.assertEqual(values["C"], "three")
        self.assertEqual(values["EMPTY"], "")

    def test_atomic_write_is_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.json"
            common.atomic_write_json(path, {"ok": True})
            self.assertEqual(path.read_text(encoding="utf-8").strip(), '{\n  "ok": true\n}')
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_quiet_hours_wrap_midnight(self):
        os.environ["ASSISTANT_QUIET_START"] = "23:00"
        os.environ["ASSISTANT_QUIET_END"] = "07:00"
        zone = ZoneInfo("Europe/Oslo")
        self.assertTrue(common.is_quiet(datetime(2026, 1, 1, 23, 30, tzinfo=zone)))
        self.assertTrue(common.is_quiet(datetime(2026, 1, 2, 6, 59, tzinfo=zone)))
        self.assertFalse(common.is_quiet(datetime(2026, 1, 2, 12, 0, tzinfo=zone)))

    def test_parse_datetime(self):
        self.assertEqual(
            common.parse_datetime("2026-01-01T10:00:00Z"),
            datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(common.parse_datetime("not-a-date"))

    def test_split_csv(self):
        self.assertEqual(common.split_csv("a, b\nc"), ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
