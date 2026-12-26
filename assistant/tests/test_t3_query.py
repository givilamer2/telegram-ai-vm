import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "assistant_t3_query.py"
UUID = "00000000-0000-0000-0000-000000000001"


class T3QueryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.fake_t3 = self.root / "t3"
        self.fake_t3.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"thread = {{'threadId': '{UUID}', 'status': 'completed', "
            f"'updatedAt': '{datetime.now(timezone.utc).isoformat()}', "
            "'title': 'Done', 'link': 'https://t3/thread'}\n"
            "if args[:2] == ['thread', 'list']:\n"
            "    print(json.dumps([thread]))\n"
            "elif args[:2] == ['thread', 'show']:\n"
            "    print(json.dumps({'thread': thread, 'messages': "
            "[{'role': 'assistant', 'text': 'finished'}]}))\n"
            "else:\n"
            "    print(json.dumps([]))\n",
            encoding="utf-8",
        )
        self.fake_t3.chmod(0o755)
        self.projects = self.root / "projects.json"
        self.projects.write_text(json.dumps({"projects": [str(self.project)]}))
        self.outbox = self.root / "outbox"
        self.outbox.mkdir()
        (self.outbox / "one.json").write_text('{"text": "hello"}', encoding="utf-8")

    def run_query(self, command, extra_env=None):
        env = {
            **os.environ,
            "SSH_ORIGINAL_COMMAND": command,
            "T3_BIN": str(self.fake_t3),
            "T3_PROJECTS_FILE": str(self.projects),
            "T3_OUTBOX_DIR": str(self.outbox),
            **(extra_env or {}),
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_threads(self):
        result = self.run_query("threads")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload[0]["threadId"], UUID)

    def test_thread_detail(self):
        result = self.run_query(f"thread {UUID}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["messages"][0]["text"], "finished")

    def test_outbox_and_ack(self):
        result = self.run_query("outbox")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload[0]["name"], "one.json")
        result = self.run_query("outbox-ack one.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.outbox / "sent" / "one.json").exists())

    def test_gcp_credits(self):
        helper = self.root / "gcp-credits"
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "print(json.dumps({'ok': True, 'total_remaining': 195.42, "
            "'currency': 'SGD'}))\n",
            encoding="utf-8",
        )
        helper.chmod(0o755)
        result = self.run_query(
            "gcp-credits", {"T3_GCP_CREDITS_BIN": str(helper)}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["total_remaining"], 195.42)
        self.assertEqual(payload["currency"], "SGD")

    def test_gcp_credits_failure(self):
        helper = self.root / "gcp-credits-fail"
        helper.write_text(
            "#!/bin/sh\n"
            "echo 'session expired' >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        helper.chmod(0o755)
        result = self.run_query(
            "gcp-credits", {"T3_GCP_CREDITS_BIN": str(helper)}
        )
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertIn("session expired", payload["error"])

    def test_reap_chromium(self):
        fake_reaper = self.root / "reaper"
        fake_reaper.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "print(json.dumps({'argv': sys.argv[1:]}))\n",
            encoding="utf-8",
        )
        fake_reaper.chmod(0o755)
        env = {
            **os.environ,
            "SSH_ORIGINAL_COMMAND": "reap-chromium --kill --json",
            "T3_REAPER_BIN": str(fake_reaper),
        }
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"], ["--kill", "--json"])

    def test_reap_chromium_rejects_extra_flags(self):
        result = self.run_query("reap-chromium --force")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["error"], "denied")

    def test_denied(self):
        result = self.run_query("rm -rf /")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["error"], "denied")


if __name__ == "__main__":
    unittest.main()
