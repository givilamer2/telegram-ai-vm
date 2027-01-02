import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import attention  # noqa: E402
import completed_issues  # noqa: E402
import proactive  # noqa: E402


class ProactiveJobFailureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        old_state_dir = proactive.STATE_DIR
        proactive.STATE_DIR = self.root
        self.addCleanup(setattr, proactive, "STATE_DIR", old_state_dir)

    def test_failure_logs_structured_json_without_attention_card(self):
        error = completed_issues.GitHubIssueSearchError(
            "GitHub issue search returned HTTP 403: secondary rate limit",
            status_code=403,
            retry_after_seconds=120.0,
            backoff_seconds=120.0,
            cooldown_until="2027-01-02T08:00:00+00:00",
            rate_limited=True,
            retryable=True,
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            proactive.record_job_status(
                "github_issues", duration_ms=42.5, error=error
            )
        output = stderr.getvalue()
        json_lines = [
            line.split(" ", 1)[1]
            for line in output.strip().splitlines()
            if "{" in line
        ]
        self.assertTrue(json_lines)
        payload = json.loads(json_lines[-1])
        self.assertEqual(payload["event"], "proactive_job_failed")
        self.assertEqual(payload["job"], "github_issues")
        self.assertEqual(
            payload["error_type"], "GitHubIssueSearchError"
        )
        self.assertEqual(payload["http_status"], 403)
        self.assertEqual(payload["retry_after_seconds"], 120.0)
        self.assertEqual(payload["backoff_seconds"], 120.0)
        self.assertEqual(
            payload["cooldown_until"], "2027-01-02T08:00:00+00:00"
        )
        self.assertEqual(payload["duration_ms"], 42)
        self.assertIn("secondary rate limit", payload["error"])
        self.assertNotIn("documentation_url", payload["error"])
        self.assertNotIn("free-pro-team", payload["error"])

        self.assertEqual(
            attention.active_items(state_dir=self.root), []
        )
        state_path = self.root / "attention.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(
                "proactive-job-github_issues", state.get("items", {})
            )
        status = json.loads(
            (self.root / "job-status.json").read_text(encoding="utf-8")
        )
        entry = status["jobs"]["github_issues"]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["http_status"], 403)
        self.assertEqual(entry["retry_after_seconds"], 120.0)
        self.assertEqual(entry["backoff_seconds"], 120.0)
        self.assertNotIn("documentation_url", entry["error"])
        self.assertLessEqual(len(entry["error"]), 240)

    def test_failure_prunes_preexisting_proactive_item_and_keeps_real_cards(self):
        now = datetime(2027, 1, 2, 8, 0, tzinfo=timezone.utc)
        state_path = self.root / "attention.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": {
                        "proactive-job-github_issues": {
                            "id": "proactive-job-github_issues",
                            "category": "Quota / Health Warnings",
                            "title": "Proactive job failed: github_issues",
                            "detail": (
                                "GitHub issue search returned HTTP 403: "
                                '{"documentation_url": "https://docs.github.com/x", '
                                '"message": "secondary rate limit"}'
                            ),
                            "url": "",
                            "severity": "warning",
                            "source": "proactive:jobs",
                            "notify": False,
                        },
                        "login-example": {
                            "id": "login-example",
                            "category": "Logins / Human Gates",
                            "title": "Sign in to Example",
                            "detail": "Session expired",
                            "url": "https://example.com/login",
                            "severity": "urgent",
                            "source": "test",
                            "notify": True,
                        },
                        "bounty-approval-1": {
                            "id": "bounty-approval-1",
                            "category": "Approvals / Bounty",
                            "title": "Approval needed: Bounty #1",
                            "detail": "DemoPortal · $100 estimated",
                            "url": "https://example.com/bounty/1",
                            "severity": "urgent",
                            "source": "test",
                            "portal": "DemoPortal",
                            "notify": True,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            proactive.record_job_status(
                "github_issues",
                duration_ms=12.0,
                error=RuntimeError("temporary search failure"),
            )
        self.assertIn("proactive_job_failed", stderr.getvalue())
        items = attention.active_items(state_dir=self.root, now=now)
        self.assertEqual(
            {item["id"] for item in items},
            {"login-example", "bounty-approval-1"},
        )
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertNotIn(
            "proactive-job-github_issues", persisted["items"]
        )
        cards = attention.render_dashboard_cards(
            items,
            now=now,
            tracker_public_url="https://tracker.example",
        )
        by_key = {card["key"]: card for card in cards}
        self.assertEqual(
            set(by_key),
            {
                "status",
                "bounty_approvals",
                "item:login-example",
            },
        )
        self.assertIn("2 items", by_key["status"]["html"])
        rendered = json.dumps(cards)
        self.assertNotIn("Proactive job failed", rendered)
        self.assertNotIn("documentation_url", rendered)

    def test_success_resolves_any_stale_proactive_item(self):
        state_path = self.root / "attention.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": {
                        "proactive-job-github_issues": {
                            "id": "proactive-job-github_issues",
                            "category": "Quota / Health Warnings",
                            "title": "Proactive job failed: github_issues",
                            "detail": "raw",
                            "severity": "warning",
                            "source": "proactive:jobs",
                            "notify": False,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            proactive.record_job_status(
                "github_issues",
                duration_ms=5.0,
                result={"count": 1, "login": "givilamer2"},
            )
        persisted = json.loads(
            state_path.read_text(encoding="utf-8")
        )
        self.assertNotIn(
            "proactive-job-github_issues", persisted["items"]
        )

    def test_github_issues_cadence_is_reduced(self):
        intervals = dict(proactive.JOBS)
        self.assertGreaterEqual(intervals["github_issues"], 1800)


if __name__ == "__main__":
    unittest.main()
