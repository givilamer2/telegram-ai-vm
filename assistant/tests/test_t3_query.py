import json
import os
import sqlite3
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

    def test_threads_restore_full_titles_from_first_user_message(self):
        full_text = "A long task title that must not be truncated on the dashboard"
        self.fake_t3.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"thread = {{'threadId': '{UUID}', 'status': 'completed', "
            f"'updatedAt': '{datetime.now(timezone.utc).isoformat()}', "
            "'title': 'A long task title that must not be tr...', "
            "'link': 'https://t3/thread'}\n"
            "if args[:2] == ['thread', 'list']:\n"
            "    print(json.dumps([thread]))\n"
            "elif args[:2] == ['thread', 'show']:\n"
            "    print(json.dumps({'thread': thread, 'messages': []}))\n"
            "else:\n"
            "    print(json.dumps([]))\n",
            encoding="utf-8",
        )
        self.fake_t3.chmod(0o755)
        state_db = self.root / "statev2.sqlite"
        connection = sqlite3.connect(state_db)
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_messages "
            "(thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)"
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?)",
            (
                UUID,
                "user",
                "2026-01-01T10:00:00Z",
                json.dumps({"createdBy": "user", "text": full_text}),
            ),
        )
        connection.commit()
        connection.close()
        result = self.run_query("threads", {"T3_STATE_DB": str(state_db)})
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload[0]["title"], full_text)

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

    def test_gcp_credits_removed_from_t3_query(self):
        result = self.run_query("gcp-credits")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["error"], "denied")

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
