"""Tests for the stray Chromium reaper."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import reap_chromium  # noqa: E402


class ReapChromiumTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.proc = Path(self.temporary.name) / "proc"
        self.proc.mkdir()
        self.uid = os.getuid()

    def add_process(self, pid, name, ppid, args, uid=None, exe=None):
        directory = self.proc / str(pid)
        directory.mkdir()
        owner = self.uid if uid is None else uid
        (directory / "status").write_text(
            f"Name:\t{name}\n"
            f"Uid:\t{owner}\t{owner}\t{owner}\t{owner}\n"
            f"PPid:\t{ppid}\n"
            "VmRSS:\t 2048 kB\n",
            encoding="utf-8",
        )
        (directory / "cmdline").write_bytes(
            b"\0".join(argument.encode() for argument in args) + b"\0"
        )
        if exe:
            os.symlink(exe, directory / "exe")

    def run_main(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = reap_chromium.main(["--proc-root", str(self.proc), *args])
        return code, output.getvalue()

    def test_scan_matches_names_not_arguments(self):
        self.add_process(
            100,
            "chrome",
            1,
            ["/usr/bin/chrome", "--user-data-dir=/tmp/test-profile"],
            exe="/usr/bin/chrome",
        )
        self.add_process(
            101,
            "python3",
            1,
            ["python3", "-c", "print('chromium')"],
            exe="/usr/bin/python3",
        )
        self.add_process(
            102,
            "chrome",
            1,
            ["/usr/bin/chrome"],
            uid=self.uid + 1,
            exe="/usr/bin/chrome",
        )
        processes = reap_chromium.scan(self.proc)
        self.assertEqual([item["pid"] for item in processes], [100])

    def test_stray_orphan_and_temp_profile(self):
        self.add_process(100, "chrome", 1, ["chrome"])
        self.add_process(
            101,
            "chromium",
            500,
            ["chromium", "--user-data-dir=/tmp/chrome-test"],
        )
        self.add_process(
            102,
            "chrome",
            500,
            ["chrome", "--user-data-dir=/home/user/.config/chrome"],
        )
        processes = {item["pid"]: item for item in reap_chromium.scan(self.proc)}
        self.assertTrue(reap_chromium.is_stray(processes[100]))
        self.assertTrue(reap_chromium.is_stray(processes[101]))
        self.assertFalse(reap_chromium.is_stray(processes[102]))

    def test_dry_run_reports_stray_and_managed(self):
        self.add_process(100, "chrome", 1, ["chrome"])
        self.add_process(
            101,
            "chrome",
            500,
            ["chrome", "--user-data-dir=/home/user/.config/chrome"],
        )
        code, output = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual([item["pid"] for item in payload["stray"]], [100])
        self.assertEqual([item["pid"] for item in payload["managed"]], [101])
        self.assertEqual(payload["targets"], [100])
        self.assertEqual(payload["killed"], [])

    def test_all_targets_managed_browser(self):
        self.add_process(
            101,
            "chrome",
            500,
            ["chrome", "--user-data-dir=/home/user/.config/chrome"],
        )
        code, output = self.run_main("--json", "--all")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["targets"], [101])

    def test_no_processes(self):
        code, output = self.run_main("--json")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["stray"], [])
        self.assertEqual(payload["managed"], [])


if __name__ == "__main__":
    unittest.main()
