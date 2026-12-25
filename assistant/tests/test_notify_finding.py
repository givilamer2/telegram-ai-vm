import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "notify_finding.py"


class NotifyFindingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.outbox = self.root / "outbox"

    def run_script(self, *args):
        env = {**os.environ, "ASSISTANT_OUTBOX_DIR": str(self.outbox)}
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def base_args(self):
        return [
            "--target", "Omarchy (HackerOne)",
            "--severity", "high",
            "--status", "verified",
            "--title", "Local root via PAM PATH",
            "--summary", "An autologin user can execute a root PAM hook command.",
            "--evidence", "omarchy-recon/pam-env-path-lpe/report.md",
            "--repo", "bug-bounty",
        ]

    def test_writes_outbox_payload(self):
        result = self.run_script(*self.base_args())
        self.assertEqual(result.returncode, 0, result.stderr)
        files = list(self.outbox.glob("finding-*.json"))
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["kind"], "bug_found")
        self.assertEqual(payload["severity"], "High")
        self.assertEqual(payload["status"], "Verified")
        self.assertEqual(payload["repo"], "bug-bounty")
        self.assertIn("**New bug found — Omarchy (HackerOne)** · High", payload["text"])
        self.assertIn("Local root via PAM PATH", payload["text"])
        self.assertIn("Status: Verified", payload["text"])
        self.assertIn("Evidence: omarchy-recon/pam-env-path-lpe/report.md", payload["text"])

    def test_dedupes_same_evidence(self):
        first = self.run_script(*self.base_args())
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_script(*self.base_args())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already notified", second.stdout)
        self.assertEqual(len(list(self.outbox.glob("finding-*.json"))), 1)

    def test_dedupes_after_sent(self):
        first = self.run_script(*self.base_args())
        self.assertEqual(first.returncode, 0, first.stderr)
        pending = next(self.outbox.glob("finding-*.json"))
        sent_dir = self.outbox / "sent"
        sent_dir.mkdir()
        pending.replace(sent_dir / pending.name)
        second = self.run_script(*self.base_args())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already notified", second.stdout)
        self.assertEqual(list(self.outbox.glob("finding-*.json")), [])

    def test_force_rewrites(self):
        self.assertEqual(self.run_script(*self.base_args()).returncode, 0)
        forced = self.run_script(*self.base_args(), "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertIn("queued:", forced.stdout)
        self.assertEqual(len(list(self.outbox.glob("finding-*.json"))), 1)

    def test_absolute_evidence_normalizes_to_repo_relative(self):
        args = self.base_args()
        args[args.index("--repo") + 1] = "bug-bounty"
        args[args.index("--evidence") + 1] = str(
            Path.home() / ".t3/projects/bug-bounty/omarchy-recon/pam-env-path-lpe/report.md"
        )
        # Dedupe key is stable regardless of relative vs absolute evidence.
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertEqual(payload["evidence"], "omarchy-recon/pam-env-path-lpe/report.md")
        again = self.run_script(*self.base_args())
        self.assertIn("already notified", again.stdout)

    def test_rejects_unknown_severity_and_status(self):
        args = self.base_args()
        args[args.index("--severity") + 1] = "catastrophic"
        self.assertEqual(self.run_script(*args).returncode, 2)
        args = self.base_args()
        args[args.index("--status") + 1] = "maybe"
        self.assertEqual(self.run_script(*args).returncode, 2)

    def test_rejects_non_http_link(self):
        args = [*self.base_args(), "--link", "t3-thread://abc"]
        self.assertEqual(self.run_script(*args).returncode, 2)

    def test_dry_run_does_not_write(self):
        result = self.run_script(*self.base_args(), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("New bug found", result.stdout)
        self.assertFalse(self.outbox.exists())


if __name__ == "__main__":
    unittest.main()
