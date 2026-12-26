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
        self.projects_dir = self.root / "projects"

    def run_script(self, *args):
        env = {
            **os.environ,
            "ASSISTANT_OUTBOX_DIR": str(self.outbox),
            "ASSISTANT_PROJECTS_DIR": str(self.projects_dir),
            "ASSISTANT_BOUNTIES_FILE": str(self.root / "finding-bounties.json"),
        }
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
            "--evidence", "hackerone/claimable/0007-omarchy-pam-env-path-lpe_bug/report.md",
            "--repo", "bug-bounty",
            "--claimable", "yes",
            "--bounty-estimate", "1500",
        ]

    def test_requires_unique_int_bug_id_prefix(self):
        for evidence in (
            "hackerone/claimable/omarchy-pam-env-path-lpe_bug/report.md",
            "hackerone/claimable/0000-omarchy-pam-env-path-lpe_bug/report.md",
        ):
            args = self.base_args()
            args[args.index("--evidence") + 1] = evidence
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unique integer bug ID", result.stderr)

    def test_rejects_duplicate_bug_id_across_repo(self):
        repo = self.projects_dir / "bug-bounty"
        (repo / "hackerone/claimable/0007-one_bug").mkdir(parents=True)
        (repo / "hackerone/non-claimable/0007-other_bug").mkdir(parents=True)
        args = self.base_args()
        args[args.index("--evidence") + 1] = (
            "hackerone/claimable/0007-one_bug/report.md"
        )
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("already used by", result.stderr)
        self.assertIn("hackerone/non-claimable/0007-other_bug", result.stderr)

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
        self.assertEqual(
            payload["text"],
            "🐛 **Bug #7** · 🔴 **HIGH — Omarchy (HackerOne)**\n"
            "\n"
            "**Local root via PAM PATH**\n"
            "\n"
            "💰 **Est. bounty:** `$1,500`\n"
            "📈 **Cumulative bounty:** `$1,500`\n"
            "\n"
            "🔗 [Open report](https://github.com/givilamer2/bug-bounty/blob/main/"
            "hackerone/claimable/0007-omarchy-pam-env-path-lpe_bug/report.md) · ✅ Verified",
        )
        self.assertEqual(payload["bug_id"], 7)
        self.assertEqual(payload["bounty_estimate"], 1500)
        self.assertEqual(payload["cumulative_bounty"], 1500)
        self.assertEqual(
            payload["summary"],
            "An autologin user can execute a root PAM hook command.",
        )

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

    def test_cumulative_adds_distinct_findings(self):
        self.assertEqual(self.run_script(*self.base_args()).returncode, 0)
        args = self.base_args()
        args[args.index("--evidence") + 1] = "hackerone/claimable/0013-other_bug/report.md"
        args[args.index("--title") + 1] = "Second finding"
        args[args.index("--bounty-estimate") + 1] = "2500"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payloads = [
            json.loads(path.read_text())
            for path in self.outbox.glob("finding-*.json")
        ]
        second = next(p for p in payloads if p["title"] == "Second finding")
        self.assertIn("💰 **Est. bounty:** `$2,500`", second["text"])
        self.assertIn("📈 **Cumulative bounty:** `$4,000`", second["text"])
        ledger = json.loads((self.root / "finding-bounties.json").read_text())
        self.assertEqual(len(ledger["findings"]), 2)

    def test_force_replaces_estimate_in_cumulative(self):
        self.assertEqual(self.run_script(*self.base_args()).returncode, 0)
        args = [*self.base_args(), "--force"]
        args[args.index("--bounty-estimate") + 1] = "2000"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertIn("💰 **Est. bounty:** `$2,000`", payload["text"])
        self.assertIn("📈 **Cumulative bounty:** `$2,000`", payload["text"])
        ledger = json.loads((self.root / "finding-bounties.json").read_text())
        self.assertEqual(len(ledger["findings"]), 1)

    def test_bounty_estimate_formats_and_validates(self):
        args = self.base_args()
        args[args.index("--bounty-estimate") + 1] = "$2,500"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertEqual(payload["bounty_estimate"], 2500)
        for bad in ("-1", "0", "lots", ""):
            args = self.base_args()
            args[args.index("--bounty-estimate") + 1] = bad
            self.assertEqual(self.run_script(*args).returncode, 2)

    def test_non_claimable_alert_includes_reason_without_affecting_cumulative(self):
        self.assertEqual(self.run_script(*self.base_args()).returncode, 0)
        args = self.base_args()
        args[args.index("--evidence") + 1] = (
            "hackerone/non-claimable/0008-omarchy-migration-path-lpe_bug/report.md"
        )
        args[args.index("--title") + 1] = "Migration sudo env PATH is hardening only"
        args[args.index("--claimable") + 1] = "no"
        args.extend(["--reason", "Same-user hardening only; no privilege boundary ($0)."])
        args[args.index("--bounty-estimate") + 1] = "0"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payloads = [
            json.loads(path.read_text())
            for path in self.outbox.glob("finding-*.json")
        ]
        non = next(p for p in payloads if p["title"].startswith("Migration"))
        self.assertEqual(non["claimable"], False)
        self.assertEqual(
            non["text"],
            "🐛 **Bug #8** · 🔴 **HIGH — Omarchy (HackerOne)**\n"
            "\n"
            "**Migration sudo env PATH is hardening only**\n"
            "\n"
            "> ⚠️ **Non-claimable:** Same-user hardening only; no privilege boundary ($0).\n"
            "\n"
            "📈 **Cumulative bounty:** `$1,500`\n"
            "\n"
            "🔗 [Open report](https://github.com/givilamer2/bug-bounty/blob/main/"
            "hackerone/non-claimable/0008-omarchy-migration-path-lpe_bug/report.md) "
            "· ❌ Non-claimable",
        )
        ledger = json.loads((self.root / "finding-bounties.json").read_text())
        self.assertEqual(len(ledger["findings"]), 1)

    def test_non_claimable_requires_reason(self):
        args = self.base_args()
        args[args.index("--evidence") + 1] = (
            "hackerone/non-claimable/0008-omarchy-migration-path-lpe_bug/report.md"
        )
        args[args.index("--claimable") + 1] = "no"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--reason is required", result.stderr)

    def test_non_claimable_rejects_claimable_folder(self):
        args = self.base_args()
        args[args.index("--claimable") + 1] = "no"
        args.extend(["--reason", "not claimable"])
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "<scope>/{to_review,non-claimable,submitted}/",
            result.stderr,
        )

    def test_to_review_alert_renders_in_review(self):
        args = self.base_args()
        args[args.index("--evidence") + 1] = (
            "hackerone/to_review/0013-omarchy-needs-work_bug/report.md"
        )
        args[args.index("--claimable") + 1] = "no"
        args.extend(["--reason", "Needs live repro; re-review scheduled."])
        args[args.index("--bounty-estimate") + 1] = "0"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertIn("> 🔎 **In review:** Needs live repro; re-review scheduled.", payload["text"])
        self.assertIn("🔎 In review", payload["text"])
        self.assertNotIn("❌ Non-claimable", payload["text"])
        self.assertIn("to-review", result.stdout)
        ledger = json.loads((self.root / "finding-bounties.json").read_text())
        self.assertEqual(ledger["findings"], {})

    def test_submitted_path_is_allowed_and_keeps_stable_finding_key(self):
        self.assertEqual(self.run_script(*self.base_args()).returncode, 0)
        args = [
            *self.base_args(),
            "--force",
            "--submission-url",
            "https://hackerone.com/reports/12345",
        ]
        args[args.index("--evidence") + 1] = (
            "hackerone/submitted/0007-omarchy-pam-env-path-lpe_bug/report.md"
        )
        args[args.index("--bounty-estimate") + 1] = "2000"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        ledger = json.loads((self.root / "finding-bounties.json").read_text())
        self.assertEqual(len(ledger["findings"]), 1)
        self.assertIn("bug-bounty|hackerone/bug-7", ledger["findings"])
        self.assertEqual(list(ledger["findings"].values())[0]["estimate"], 2000)
        self.assertEqual(list(ledger["findings"].values())[0]["bug_id"], 7)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertEqual(payload["submission_url"], "https://hackerone.com/reports/12345")
        self.assertIn("🔗 [Submission](https://hackerone.com/reports/12345)", payload["text"])
        self.assertIn("📄 [Report](", payload["text"])

    def test_non_claimable_submitted_path(self):
        args = self.base_args()
        args[args.index("--evidence") + 1] = "google-bbp/submitted/0010-flow_bug/report.md"
        args[args.index("--claimable") + 1] = "no"
        args[args.index("--status") + 1] = "submitted"
        args.extend(
            [
                "--reason",
                "Claimable borderline; submitted to Google VRP.",
                "--submission-url",
                "https://issuetracker.google.com/issues/123",
            ]
        )
        args[args.index("--bounty-estimate") + 1] = "0"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertIn(
            "🔗 [Submission](https://issuetracker.google.com/issues/123) · "
            "📄 [Report](https://github.com/givilamer2/bug-bounty/blob/main/"
            "google-bbp/submitted/0010-flow_bug/report.md) · ❌ Non-claimable · 📤 Submitted",
            payload["text"],
        )

    def test_submission_url_auto_detected_from_submission_md(self):
        finding_dir = self.projects_dir / "bug-bounty/google-bbp/submitted/0010-flow_bug"
        finding_dir.mkdir(parents=True)
        (finding_dir / "submission.md").write_text(
            "- Bug Hunters report issue: https://issuetracker.google.com/issues/600636620\n",
            encoding="utf-8",
        )
        args = self.base_args()
        args[args.index("--evidence") + 1] = "google-bbp/submitted/0010-flow_bug/report.md"
        args[args.index("--claimable") + 1] = "no"
        args[args.index("--status") + 1] = "submitted"
        args.extend(["--reason", "Borderline."])
        args[args.index("--bounty-estimate") + 1] = "0"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertEqual(
            payload["submission_url"],
            "https://issuetracker.google.com/issues/600636620",
        )
        self.assertIn("[Submission](https://issuetracker.google.com/issues/600636620)", payload["text"])

    def test_submitted_requires_submission_url(self):
        args = self.base_args()
        args[args.index("--evidence") + 1] = "hackerone/submitted/0013-new_bug/report.md"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("require a submission URL", result.stderr)

    def test_absolute_evidence_normalizes_to_repo_relative(self):
        args = self.base_args()
        args[args.index("--repo") + 1] = "bug-bounty"
        args[args.index("--evidence") + 1] = str(
            self.projects_dir
            / "bug-bounty/hackerone/claimable/0007-omarchy-pam-env-path-lpe_bug/report.md"
        )
        # Dedupe key is stable regardless of relative vs absolute evidence.
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertEqual(
            payload["evidence"],
            "hackerone/claimable/0007-omarchy-pam-env-path-lpe_bug/report.md",
        )
        again = self.run_script(*self.base_args())
        self.assertIn("already notified", again.stdout)

    def test_rejects_non_bug_bounty_repo(self):
        args = self.base_args()
        args[args.index("--repo") + 1] = "penetration-test"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("only for the bug-bounty repository", result.stderr)

    def test_rejects_unclassified_or_non_claimable_evidence(self):
        for evidence in (
            "hackerone/0007-omarchy-pam-env-path-lpe_bug/report.md",
            "hackerone/to_review/0013-omarchy-needs-work_bug/report.md",
            "hackerone/non-claimable/0008-omarchy-migration-path-lpe_bug/report.md",
            "google-bbp/0010-flow-tools-preconnect-exfil_bug/report.md",
        ):
            args = self.base_args()
            args[args.index("--evidence") + 1] = evidence
            result = self.run_script(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("must live under", result.stderr)

    def test_accepts_google_claimable_path(self):
        args = self.base_args()
        args[args.index("--evidence") + 1] = "google-bbp/claimable/0013-flow_bug/report.md"
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertIn(
            "https://github.com/givilamer2/bug-bounty/blob/main/"
            "google-bbp/claimable/0013-flow_bug/report.md",
            payload["text"],
        )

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

    def test_requires_report_on_github_main(self):
        repo_dir = self.projects_dir / "bug-bounty"
        repo_dir.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
        report = repo_dir / "hackerone/claimable/0007-omarchy-pam-env-path-lpe_bug/report.md"
        report.parent.mkdir(parents=True)
        report.write_text("# report\n", encoding="utf-8")
        result = self.run_script(*self.base_args())
        self.assertEqual(result.returncode, 1)
        self.assertIn("not pushed to GitHub main", result.stderr)
        self.assertFalse(self.outbox.exists())

        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
        subprocess.run(
            [
                "git", "-C", str(repo_dir),
                "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "-q", "-m", "report",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "update-ref", "refs/remotes/origin/main", "HEAD"],
            check=True,
        )
        result = self.run_script(*self.base_args())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_link_override_and_candidate_status(self):
        args = [*self.base_args(), "--link", "https://example.com/bug", "--status", "candidate"]
        self.assertEqual(self.run_script(*args).returncode, 0)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertIn("🔗 [Open report](https://example.com/bug) · ✅ Candidate", payload["text"])

    def test_summary_is_optional(self):
        args = self.base_args()
        del args[args.index("--summary") : args.index("--summary") + 2]
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(next(self.outbox.glob("finding-*.json")).read_text())
        self.assertNotIn("An autologin", payload["text"])

    def test_dry_run_does_not_write(self):
        result = self.run_script(*self.base_args(), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("🔴 **HIGH — Omarchy", result.stdout)
        self.assertIn("📈 **Cumulative bounty:** `$1,500`", result.stdout)
        self.assertFalse(self.outbox.exists())
        self.assertFalse((self.root / "finding-bounties.json").exists())


if __name__ == "__main__":
    unittest.main()
