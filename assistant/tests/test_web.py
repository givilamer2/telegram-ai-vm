import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import proactive  # noqa: E402
import web  # noqa: E402


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class WebDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.calendars = self.root / "calendars.json"
        self.now = datetime(2026, 12, 27, 20, 15, tzinfo=timezone.utc)
        write_json(
            self.state / "job-status.json",
            {
                "updated_at": self.now.isoformat(),
                "jobs": {
                    "sentinel": {
                        "last_run": self.now.isoformat(),
                        "ok": True,
                        "duration_ms": 42,
                        "result": {"seen": 0, "notified": 0, "errors": 0},
                    },
                    "gcp_credits": {
                        "last_run": self.now.isoformat(),
                        "ok": True,
                        "duration_ms": 900,
                        "result": {
                            "alert": False,
                            "total_remaining": 172.769646,
                            "reason": "172.77 at or above 50",
                        },
                    },
                },
            },
        )
        write_json(
            self.state / "gcp-credits.json",
            {
                "checked_at": self.now.isoformat(),
                "total_remaining": 172.769646,
                "currency": "SGD",
                "threshold": 50.0,
                "cooldown_minutes": 720,
                "reason": "172.77 at or above 50",
                "errors": [],
                "credits": [
                    {
                        "display_name": "GCP Free Credit",
                        "remaining": 163.802094,
                        "value": 384.83,
                        "currency": "SGD",
                        "end_time": "2027-02-03T11:54:24Z",
                        "active": True,
                        "percent_remaining": 42.6,
                    }
                ],
                "last_report_date": "2026-12-27",
                "last_report_drain": 8.5723,
            },
        )
        write_json(
            self.state / "gcp-credits-history.json",
            [
                {"at": "2026-12-26T20:00:00+00:00", "total": 180.0, "currency": "SGD"},
                {"at": "2026-12-27T20:00:00+00:00", "total": 172.769646, "currency": "SGD"},
            ],
        )
        write_json(
            self.state / "calendar.json",
            {
                "generated_at": self.now.isoformat(),
                "events": [
                    {
                        "uid": "e1",
                        "summary": "Dentist <script>",
                        "location": "Trondheim",
                        "calendar": "Personal",
                        "start": "2026-12-28T09:00:00+01:00",
                        "end": "2026-12-28T10:00:00+01:00",
                        "all_day": False,
                    },
                    {
                        "uid": "old",
                        "summary": "Past event",
                        "start": "2026-12-26T09:00:00+01:00",
                        "end": "2026-12-26T10:00:00+01:00",
                        "all_day": False,
                    },
                ],
                "errors": [],
            },
        )
        write_json(
            self.state / "watches.json",
            [
                {
                    "id": "example-feed",
                    "enabled": True,
                    "source": {
                        "type": "rss",
                        "url": "https://example.com/feed.xml?secret=1",
                    },
                    "condition": {"operator": "contains", "value": "ticket"},
                    "cooldown_minutes": 360,
                }
            ],
        )
        write_json(
            self.state / "aurora.json",
            {
                "checked_at": self.now.isoformat(),
                "kp": 1.0,
                "kp_forecast": 3.7,
                "cloud": 100.0,
                "dark": True,
                "alert": False,
                "reason": "Kp 1.0 below 4",
                "errors": [],
            },
        )
        write_json(
            self.state / "t3.json",
            {
                "updated_at": "2026-12-25T22:07:30Z",
                "stats": {"seen": 1, "notified": 0, "errors": 0},
                "threads": [
                    {
                        "threadId": "t1",
                        "title": "Fix bot",
                        "status": "completed",
                        "updatedAt": "2026-12-25T22:07:30Z",
                        "link": "https://app.t3.codes/threads/x/t1",
                    }
                ],
            },
        )
        write_json(
            self.state / "completed-issues.json",
            {
                "checked_at": self.now.isoformat(),
                "login": "givilamer2",
                "window_days": 30,
                "total_count": 2,
                "issues": [
                    {
                        "number": 9,
                        "title": "GCP credit alerts and second account tracking",
                        "url": "https://github.com/givilamer2/telegram-ai-vm/issues/9",
                        "repository": "givilamer2/telegram-ai-vm",
                        "closed_at": "2026-12-27T19:49:29Z",
                    },
                    {
                        "number": 8,
                        "title": "Dashboard <script>",
                        "url": "https://github.com/givilamer2/telegram-ai-vm/issues/8",
                        "repository": "givilamer2/telegram-ai-vm",
                        "closed_at": "2026-12-27T18:00:00Z",
                    },
                ],
            },
        )
        write_json(
            self.calendars,
            [{"name": "Personal", "url": "https://calendar.example/secret.ics"}],
        )
        backup = self.backups / "assistant-20261227T031502Z.tar.gz"
        backup.write_bytes(b"x" * 1024)

    def status(self):
        return web.collect_status(
            state_dir=self.state,
            calendars_file=self.calendars,
            backups_dir=self.backups,
            now=self.now,
        )

    def test_collects_dashboard_state(self):
        payload = self.status()
        self.assertEqual(payload["gcp_credits"]["total_remaining"], 172.769646)
        self.assertEqual(payload["gcp_credits"]["currency"], "SGD")
        self.assertEqual(payload["gcp_credits"]["report_hour"], 9)
        self.assertEqual(len(payload["calendar"]["events"]), 1)
        self.assertEqual(payload["calendar"]["events"][0]["summary"], "Dentist <script>")
        self.assertEqual(payload["calendar"]["configured"], ["Personal"])
        self.assertEqual(payload["watches"]["specs"][0]["url"], "example.com/feed.xml")
        self.assertEqual(payload["aurora"]["kp"], 1.0)
        self.assertEqual(payload["t3"]["thread_count"], 1)
        self.assertFalse(payload["t3"]["thread_notifications"])
        self.assertEqual(payload["backup"]["count"], 1)
        self.assertEqual(payload["completed_issues"]["login"], "givilamer2")
        self.assertEqual(len(payload["completed_issues"]["issues"]), 2)
        self.assertEqual(
            payload["completed_issues"]["issues"][0]["closed_at"],
            "2026-12-27T19:49:29+00:00",
        )
        jobs = {job["id"]: job for job in payload["jobs"]}
        self.assertEqual(jobs["sentinel"]["summary"], "Outbox checked · No errors")
        self.assertEqual(jobs["gcp_credits"]["summary"], "$172.77 SGD remaining")
        self.assertEqual(
            jobs["github_issues"]["summary"], "2 completed recently for givilamer2"
        )
        self.assertAlmostEqual(jobs["gcp_credits"]["ok"], True)

    def test_job_intervals_match_proactive_scheduler(self):
        scheduled = dict(proactive.JOBS)
        self.assertEqual(
            {job["id"]: job["interval_seconds"] for job in web.JOBS},
            scheduled,
        )

    def test_renders_escaped_dashboard_html(self):
        page = web.render_dashboard(self.status())
        self.assertIn("Telegram assistant", page)
        self.assertIn("$172.77", page)
        self.assertIn("SGD", page)
        self.assertIn("Dentist &lt;script&gt;", page)
        self.assertNotIn("Dentist <script>", page)
        self.assertNotIn("secret.ics", page)
        self.assertNotIn("secret=1", page)
        self.assertIn("Open in T3", page)
        self.assertIn("example-feed", page)
        self.assertIn('href="https://tracker.jiaqiz.duckdns.org/"', page)
        self.assertIn("Bug tracker", page)
        self.assertIn("Completed issues", page)
        self.assertIn("2 in last 30 days · givilamer2", page)
        self.assertIn(
            'href="https://github.com/givilamer2/telegram-ai-vm/issues/9"', page
        )
        self.assertIn("GCP credit alerts and second account tracking", page)
        self.assertIn("telegram-ai-vm#9", page)
        self.assertIn("Completed <time", page)
        self.assertIn("Dashboard &lt;script&gt;", page)
        self.assertNotIn("Dashboard <script>", page)

    def test_dashboard_does_not_truncate_threads_watches_events_or_issues(self):
        threads = [
            {
                "threadId": f"t{index}",
                "title": f"Full thread title number {index} " + "with details " * 12,
                "status": "completed",
                "updatedAt": f"2026-12-27T19:{index:02d}:00Z",
                "link": f"https://app.t3.codes/threads/x/t{index}",
            }
            for index in range(15)
        ]
        write_json(
            self.state / "t3.json",
            {"updated_at": self.now.isoformat(), "threads": threads, "stats": {}},
        )
        long_path = "very-long-path/" * 12 + "feed.xml"
        long_value = "watch-condition-" * 20
        write_json(
            self.state / "watches.json",
            [
                {
                    "id": "long-watch",
                    "enabled": True,
                    "source": {"type": "rss", "url": f"https://example.com/{long_path}"},
                    "condition": {"operator": "contains", "value": long_value},
                    "cooldown_minutes": 60,
                }
            ],
        )
        events = [
            {
                "uid": f"e{index}",
                "summary": f"Event number {index}",
                "calendar": "Personal",
                "start": f"2026-12-28T{9 + index // 60:02d}:{index % 60:02d}:00+01:00",
                "end": f"2026-12-28T{10 + index // 60:02d}:{index % 60:02d}:00+01:00",
                "all_day": False,
            }
            for index in range(65)
        ]
        write_json(
            self.state / "calendar.json",
            {"generated_at": self.now.isoformat(), "events": events, "errors": []},
        )
        issues = [
            {
                "number": index,
                "title": f"Completed issue number {index}",
                "url": f"https://github.com/givilamer2/telegram-ai-vm/issues/{index}",
                "repository": "givilamer2/telegram-ai-vm",
                "closed_at": f"2026-12-27T18:{index:02d}:00Z",
            }
            for index in range(1, 56)
        ]
        write_json(
            self.state / "completed-issues.json",
            {
                "checked_at": self.now.isoformat(),
                "login": "givilamer2",
                "window_days": 30,
                "total_count": 55,
                "issues": issues,
            },
        )
        payload = self.status()
        self.assertEqual(len(payload["t3"]["threads"]), 15)
        self.assertEqual(payload["t3"]["thread_count"], 15)
        self.assertEqual(len(payload["calendar"]["events"]), 65)
        self.assertEqual(len(payload["completed_issues"]["issues"]), 55)
        self.assertEqual(payload["watches"]["specs"][0]["url"], f"example.com/{long_path}")
        self.assertEqual(payload["watches"]["specs"][0]["condition_value"], long_value)
        page = web.render_dashboard(payload)
        self.assertNotIn("Showing 12 of", page)
        self.assertIn(threads[0]["title"], page)
        self.assertIn(threads[-1]["title"], page)
        self.assertIn(f"example.com/{long_path}", page)
        self.assertIn(long_value, page)
        self.assertIn("Event number 64", page)
        self.assertIn("Completed issue number 55", page)

    def test_completed_issues_drop_unsafe_links_and_sort_newest_first(self):
        write_json(
            self.state / "completed-issues.json",
            {
                "checked_at": self.now.isoformat(),
                "login": "givilamer2",
                "window_days": 30,
                "issues": [
                    {
                        "number": 1,
                        "title": "Unsafe",
                        "url": "javascript:alert(1)",
                        "closed_at": "2026-12-27T19:00:00Z",
                    },
                    {
                        "number": 2,
                        "title": "Older",
                        "url": "https://github.com/givilamer2/platform/issues/2",
                        "repository": "givilamer2/platform",
                        "closed_at": "2026-12-27T18:00:00Z",
                    },
                    {
                        "number": 3,
                        "title": "Newer",
                        "url": "https://github.com/givilamer2/platform/issues/3",
                        "repository": "givilamer2/platform",
                        "closed_at": "2026-12-27T19:30:00Z",
                    },
                ],
            },
        )
        payload = self.status()
        issues = payload["completed_issues"]["issues"]
        self.assertEqual([issue["title"] for issue in issues], ["Newer", "Older"])
        page = web.render_dashboard(payload)
        self.assertNotIn("javascript:alert", page)
        self.assertLess(page.index("Newer"), page.index("Older"))

    def test_renders_multiple_gcp_accounts_and_partial_error(self):
        write_json(
            self.state / "gcp-credits.json",
            {
                "checked_at": self.now.isoformat(),
                "total_remaining": 172.769646,
                "currency": "SGD",
                "threshold": 50.0,
                "cooldown_minutes": 720,
                "reason": "partial credit check (1 of 2 accounts ok)",
                "errors": ["Second account: Google session is not signed in"],
                "credits": [],
                "accounts": [
                    {
                        "id": "primary",
                        "label": "Primary",
                        "billing_account": "01B052-8966BC-5C53DA",
                        "currency": "SGD",
                        "total_remaining": 172.769646,
                        "credits": [
                            {
                                "display_name": "GCP Free Credit",
                                "remaining": 172.769646,
                                "value": 384.83,
                                "currency": "SGD",
                                "end_time": "2027-02-03T11:54:24Z",
                                "active": True,
                                "percent_remaining": 44.9,
                            }
                        ],
                        "console_url": "https://console.cloud.google.com/billing/01B052-8966BC-5C53DA/credits",
                        "error": None,
                    },
                    {
                        "id": "secondary",
                        "label": "Second account",
                        "billing_account": "016E86-C3A925-EEF33A",
                        "currency": "",
                        "total_remaining": None,
                        "credits": [],
                        "console_url": "https://console.cloud.google.com/billing/016E86-C3A925-EEF33A/credits",
                        "error": "Google session is not signed in",
                    },
                ],
            },
        )
        payload = self.status()
        accounts = payload["gcp_credits"]["accounts"]
        self.assertEqual([a["label"] for a in accounts], ["Primary", "Second account"])
        self.assertEqual(accounts[1]["billing_account"], "016E86-C3A925-EEF33A")
        page = web.render_dashboard(payload)
        self.assertIn("Combined across 2 accounts", page)
        self.assertIn("Primary", page)
        self.assertIn("Second account", page)
        self.assertIn("$172.77", page)
        self.assertIn("Google session is not signed in", page)
        self.assertIn("016E86-C3A925-EEF33A", page)

    def test_renders_multi_currency_accounts_without_fake_total(self):
        write_json(
            self.state / "gcp-credits.json",
            {
                "checked_at": self.now.isoformat(),
                "total_remaining": None,
                "currency": "",
                "mixed_currency": True,
                "totals_by_currency": {"SGD": 172.77, "EUR": 279.55},
                "threshold": 50.0,
                "cooldown_minutes": 720,
                "reason": "all accounts at or above 50",
                "errors": [],
                "credits": [],
                "accounts": [
                    {
                        "id": "primary",
                        "label": "Primary",
                        "billing_account": "01B052-8966BC-5C53DA",
                        "currency": "SGD",
                        "total_remaining": 172.77,
                        "credits": [],
                        "console_url": "https://console.cloud.google.com/billing/01B052-8966BC-5C53DA/credits",
                        "error": None,
                    },
                    {
                        "id": "secondary",
                        "label": "Second account",
                        "billing_account": "016E86-C3A925-EEF33A",
                        "currency": "EUR",
                        "total_remaining": 279.55,
                        "credits": [
                            {
                                "display_name": "Free Trial",
                                "remaining": 273.17,
                                "value": 273.17,
                                "currency": "EUR",
                                "end_time": "2026-12-27T05:57:29Z",
                                "active": False,
                                "percent_remaining": 100,
                            },
                            {
                                "display_name": "Free Trial",
                                "remaining": 273.17,
                                "value": 273.17,
                                "currency": "EUR",
                                "end_time": "2027-03-28T05:52:13Z",
                                "active": True,
                                "percent_remaining": 100,
                            },
                        ],
                        "console_url": "https://console.cloud.google.com/billing/016E86-C3A925-EEF33A/credits",
                        "error": None,
                    },
                ],
            },
        )
        payload = self.status()
        gcp = payload["gcp_credits"]
        self.assertIsNone(gcp["total_remaining"])
        self.assertTrue(gcp["mixed_currency"])
        self.assertEqual(gcp["totals_by_currency"], {"SGD": 172.77, "EUR": 279.55})
        page = web.render_dashboard(payload)
        self.assertIn("$172.77 SGD", page)
        self.assertIn("€279.55 EUR", page)
        self.assertEqual(page.count("Free Trial"), 1)
        self.assertIn("Balances are shown per account", page)
        self.assertNotIn("$452.32", page)
        jobs = {job["id"]: job for job in payload["jobs"]}
        self.assertIn("€279.55 EUR", jobs["gcp_credits"]["summary"])

    def test_dashboard_uses_dark_theme(self):
        css = web.DASHBOARD_CSS.read_text(encoding="utf-8")
        self.assertIn("color-scheme: dark", css)
        self.assertIn("--bg: #0e1410", css)
        self.assertIn("--accent: #64d7b0", css)

    def test_schedule_controls_are_admin_only_and_update_dashboard(self):
        import http.server
        import threading

        class Handler(web.DashboardHandler):
            state_dir = self.state
            calendars_file = self.calendars
            backups_dir = self.backups

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        with self.assertRaises(HTTPError) as ctx:
            urlopen(base + "/manage")
        self.assertEqual(ctx.exception.code, 403)

        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(base + "/api/schedules", data=b'{"job":"aurora","enabled":false}', headers={"Content-Type": "application/json"}, method="POST"))
        self.assertEqual(ctx.exception.code, 403)

        admin_headers = {"Remote-Email": "givilamer2@gmail.com"}
        request = Request(
            base + "/api/schedules",
            data=b'{"job":"aurora","enabled":false}',
            headers={**admin_headers, "Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request) as response:
            result = json.loads(response.read().decode())
        self.assertTrue(result["ok"])
        self.assertFalse(result["schedule"]["jobs"]["aurora"]["enabled"])

        with urlopen(base + "/api/status") as response:
            status = json.loads(response.read().decode())
        jobs = {job["id"]: job for job in status["jobs"]}
        self.assertFalse(jobs["aurora"]["enabled"])

        with urlopen(base + "/") as response:
            public_html = response.read().decode()
        self.assertIn("Disabled", public_html)
        self.assertIn('href="/manage"', public_html)

        with urlopen(Request(base + "/manage", headers=admin_headers)) as response:
            manage_html = response.read().decode()
        self.assertIn("Schedule controls", manage_html)
        self.assertIn("Enable", manage_html)
        self.assertIn('action="/api/schedules"', manage_html)

    def test_missing_state_renders_cleanly(self):
        empty = self.root / "empty"
        empty.mkdir()
        payload = web.collect_status(
            state_dir=empty,
            calendars_file=self.root / "missing-calendars.json",
            backups_dir=self.root / "missing-backups",
            now=self.now,
        )
        page = web.render_dashboard(payload)
        self.assertIn("Unavailable", page)
        self.assertIn("No upcoming events", page)
        self.assertIn("No watches configured", page)
        self.assertIn("No T3 thread snapshot", page)
        self.assertIn("No recently completed issues", page)
        self.assertIn("Not run yet", page)

    def test_gcp_failure_is_visible(self):
        write_json(
            self.state / "gcp-credits.json",
            {
                "checked_at": self.now.isoformat(),
                "total_remaining": None,
                "currency": "SGD",
                "reason": "credit check failed",
                "errors": ["Google session is not signed in"],
            },
        )
        payload = self.status()
        jobs = {job["id"]: job for job in payload["jobs"]}
        self.assertFalse(jobs["gcp_credits"]["ok"])
        self.assertIn("Credit check failed", jobs["gcp_credits"]["summary"])
        page = web.render_dashboard(payload)
        self.assertIn("Google session is not signed in", page)


if __name__ == "__main__":
    unittest.main()
