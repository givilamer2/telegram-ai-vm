import os
import shlex
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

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

    def test_notify_is_immediate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sent = root / "sent.txt"
            script = root / "notify"
            script.write_text(
                f"#!/bin/sh\nprintf '%s' \"$1\" > {shlex.quote(str(sent))}\n",
                encoding="utf-8",
            )
            os.chmod(script, 0o755)
            old = common.NOTIFY_BIN
            common.NOTIFY_BIN = str(script)
            try:
                with mock.patch.dict(
                    os.environ, {"ASSISTANT_NOTIFY_MODE": "direct"}
                ):
                    self.assertTrue(
                        common.notify("hello", priority="normal")
                    )
            finally:
                common.NOTIFY_BIN = old
            self.assertEqual(sent.read_text(encoding="utf-8"), "hello")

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
