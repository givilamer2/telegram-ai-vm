import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import gcp_credits  # noqa: E402


def payload(total=40.0, **overrides):
    data = {
        "ok": True,
        "checked_at": "2026-12-26T01:00:00Z",
        "currency": "SGD",
        "total_remaining": total,
        "credits": [
            {
                "display_name": "GCP Free Credit",
                "remaining": 31.65,
                "value": 384.83,
                "currency": "SGD",
                "end_time": "2027-02-03T11:54:24Z",
                "active": True,
            },
            {
                "display_name": "Google Developer Program premium benefit - CREDIT_TYPE_MONTHLY",
                "remaining": 8.35,
                "value": 12.83,
                "currency": "SGD",
                "end_time": "2027-11-29T13:35:19Z",
                "active": True,
            },
        ],
        "console_url": "https://console.cloud.google.com/billing/x/credits?project=y",
    }
    data.update(overrides)
    return data


def account_entry(
    account_id="primary",
    label="Primary",
    total=100.0,
    currency="SGD",
    expiry="2027-02-03T11:54:24Z",
    error=None,
    **overrides,
):
    credits = []
    if expiry is not None:
        credits = [
            {
                "display_name": "GCP Free Credit",
                "remaining": total,
                "value": total,
                "currency": currency,
                "end_time": expiry,
                "active": True,
            }
        ]
    entry = {
        "id": account_id,
        "label": label,
        "currency": currency,
        "total_remaining": total,
        "credits": credits,
        "error": error,
        "checked_at": "2027-01-01T00:00:00Z",
    }
    entry.update(overrides)
    return entry


def snapshot_entry(at, balance, account_id="primary", currency="SGD"):
    return {
        "at": at.isoformat() if isinstance(at, datetime) else at,
        "account_id": account_id,
        "currency": currency,
        "total_remaining": balance,
    }


class GcpCreditsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.old_state = gcp_credits.STATE_DIR
        gcp_credits.STATE_DIR = self.root
        self.addCleanup(setattr, gcp_credits, "STATE_DIR", self.old_state)
        self.sent = []

    def notify(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return True

    def test_above_threshold_does_not_alert(self):
        now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)
        state = gcp_credits.run_once(
            now=now,
            fetch_fn=lambda: payload(total=195.42),
            notify_fn=self.notify,
        )
        self.assertFalse(state["alert"])
        self.assertFalse(state["below_threshold"])
        self.assertIn("at or above 50", state["reason"])
        self.assertEqual(self.sent, [])
        saved = gcp_credits.load_json(self.root / "gcp-credits.json", {})
        self.assertEqual(saved["total_remaining"], 195.42)
        self.assertIsNone(saved["last_alert_at"])

    def test_alerts_once_then_cooldown_then_reminder_and_rearms(self):
        now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)
        query = lambda: payload(total=40.0)
        state = gcp_credits.run_once(
            now=now, fetch_fn=query, notify_fn=self.notify, cooldown_minutes=720
        )
        self.assertTrue(state["alert"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("GCP credits low", self.sent[0][0])
        self.assertEqual(self.sent[0][1]["priority"], "urgent")

        state = gcp_credits.run_once(
            now=now + timedelta(hours=1),
            fetch_fn=query,
            notify_fn=self.notify,
            cooldown_minutes=720,
        )
        self.assertFalse(state["alert"])
        self.assertIn("cooldown", state["reason"])
        self.assertEqual(len(self.sent), 1)

        state = gcp_credits.run_once(
            now=now + timedelta(hours=13),
            fetch_fn=query,
            notify_fn=self.notify,
            cooldown_minutes=720,
        )
        self.assertTrue(state["alert"])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("reminder", state["reason"])

        state = gcp_credits.run_once(
            now=now + timedelta(hours=14),
            fetch_fn=lambda: payload(total=75.0),
            notify_fn=self.notify,
            cooldown_minutes=720,
        )
        self.assertFalse(state["alert"])
        self.assertFalse(state["below_threshold"])

        state = gcp_credits.run_once(
            now=now + timedelta(hours=15),
            fetch_fn=query,
            notify_fn=self.notify,
            cooldown_minutes=720,
        )
        self.assertTrue(state["alert"])
        self.assertEqual(len(self.sent), 3)

    def test_threshold_is_configurable(self):
        now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)
        state = gcp_credits.run_once(
            now=now,
            fetch_fn=lambda: payload(total=40.0),
            notify_fn=self.notify,
            threshold=20.0,
        )
        self.assertFalse(state["alert"])
        self.assertEqual(self.sent, [])

    def test_check_failure_keeps_previous_alert_state(self):
        now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)
        gcp_credits.atomic_write_json(
            self.root / "gcp-credits.json",
            {
                "below_threshold": True,
                "last_alert_at": "2026-12-25T20:00:00+00:00",
                "last_alert_total": 41.0,
                "currency": "SGD",
            },
        )

        def failing():
            raise RuntimeError("credits service failed")

        state = gcp_credits.run_once(
            now=now, fetch_fn=failing, notify_fn=self.notify
        )
        self.assertFalse(state["alert"])
        self.assertEqual(state["reason"], "credit check failed")
        self.assertTrue(state["errors"])
        self.assertEqual(state["last_alert_at"], "2026-12-25T20:00:00+00:00")
        self.assertTrue(state["below_threshold"])
        self.assertEqual(self.sent, [])

    def test_dry_run_is_side_effect_free(self):
        now = datetime(2026, 12, 26, 1, tzinfo=timezone.utc)
        state = gcp_credits.run_once(
            now=now,
            fetch_fn=lambda: payload(total=40.0),
            notify_fn=self.notify,
            dry_run=True,
        )
        self.assertTrue(state["alert"])
        self.assertEqual(self.sent, [])
        self.assertFalse((self.root / "gcp-credits.json").exists())

    def test_build_alert_formatting(self):
        text = gcp_credits.build_alert(payload(total=40.0), 50.0)
        self.assertIn("$40.00 SGD left", text)
        self.assertIn("below the $50 threshold", text)
        self.assertIn("- Welcome credit: $31.65 SGD of $384.83 SGD (expires 3 Feb 2027)", text)
        self.assertIn(
            "- Google Developer Program: $8.35 SGD of $12.83 SGD (expires 29 Nov 2027)",
            text,
        )
        self.assertIn("[Open billing credits](https://console.cloud.google.com/", text)

    @mock.patch.dict(
        os.environ, {"GCP_CREDITS_DAILY_REPORT": "1"}
    )
    def test_daily_report_uses_24h_baseline_once_per_day(self):
        t0 = datetime(2026, 12, 25, 8, tzinfo=timezone.utc)  # 09:00 Oslo
        state = gcp_credits.run_once(
            now=t0,
            fetch_fn=lambda: payload(total=120.0),
            notify_fn=self.notify,
            threshold=50.0,
        )
        self.assertFalse(state["report_sent"])
        self.assertEqual(self.sent, [])
        self.assertTrue((self.root / "gcp-credits-history.json").exists())

        t1 = t0 + timedelta(hours=24)
        state = gcp_credits.run_once(
            now=t1,
            fetch_fn=lambda: payload(total=100.0),
            notify_fn=self.notify,
            threshold=50.0,
        )
        self.assertTrue(state["report_sent"])
        self.assertEqual(len(self.sent), 1)
        text, kwargs = self.sent[0]
        self.assertIn("**GCP credits daily report** — 26 Dec 2026", text)
        self.assertIn("Remaining: **$100.00 SGD**", text)
        self.assertIn(
            "Previous day drain: **$20.00 SGD** (from $120.00 SGD 24h ago)",
            text,
        )
        self.assertEqual(kwargs["priority"], "normal")
        self.assertEqual(state["last_report_date"], "2026-12-26")
        self.assertEqual(state["last_report_drain"], 20.0)

        state = gcp_credits.run_once(
            now=t1 + timedelta(hours=1),
            fetch_fn=lambda: payload(total=99.0),
            notify_fn=self.notify,
            threshold=50.0,
        )
        self.assertFalse(state["report_sent"])
        self.assertEqual(len(self.sent), 1)

    def test_daily_report_formatting_and_threshold_warning(self):
        now = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)  # 09:00 Oslo
        text = gcp_credits.build_daily_report(
            payload(total=48.0), 50.0, now, 60.0
        )
        self.assertIn("**GCP credits daily report** — 27 Dec 2026", text)
        self.assertIn("Remaining: **$48.00 SGD**", text)
        self.assertIn(
            "Previous day drain: **$12.00 SGD** (from $60.00 SGD 24h ago)",
            text,
        )
        self.assertIn("- Welcome credit: $31.65 SGD", text)
        self.assertIn("Below the $50 alert threshold", text)

        text = gcp_credits.build_daily_report(
            payload(total=75.0), 50.0, now, 60.0
        )
        self.assertIn("Credits increased: **$15.00 SGD**", text)
        self.assertNotIn("Below the $50 alert threshold", text)

    @mock.patch.dict(
        os.environ, {"GCP_CREDITS_DAILY_REPORT": "1"}
    )
    def test_daily_report_not_sent_before_report_hour(self):
        t0 = datetime(2026, 12, 25, 7, tzinfo=timezone.utc)  # 08:00 Oslo
        gcp_credits.atomic_write_json(
            self.root / "gcp-credits-history.json",
            [
                {
                    "at": (t0 - timedelta(hours=24)).isoformat(),
                    "total": 120.0,
                    "currency": "SGD",
                }
            ],
        )
        state = gcp_credits.run_once(
            now=t0,
            fetch_fn=lambda: payload(total=100.0),
            notify_fn=self.notify,
            threshold=50.0,
        )
        self.assertFalse(state["report_sent"])
        self.assertEqual(self.sent, [])
        # Same baseline at 09:00 Oslo sends the report.
        state = gcp_credits.run_once(
            now=t0 + timedelta(hours=1),
            fetch_fn=lambda: payload(total=100.0),
            notify_fn=self.notify,
            threshold=50.0,
        )
        self.assertTrue(state["report_sent"])
        self.assertEqual(len(self.sent), 1)

    def test_fetch_credits_rejects_error_payload(self):
        with self.assertRaisesRegex(RuntimeError, "denied"):
            gcp_credits.fetch_credits(lambda: {"error": "denied"})
        with self.assertRaisesRegex(RuntimeError, "total_remaining"):
            gcp_credits.fetch_credits(lambda: {"ok": True})

    def test_login_attention_item_uses_real_console_or_generic_fallback(self):
        fake_billing = "demo-billing"
        accounts = [
            {
                "id": "secondary",
                "label": "Second account",
                "error": "Google session is not signed in",
                "console_url": (
                    f"https://console.cloud.google.com/billing/"
                    f"{fake_billing}/credits"
                ),
            },
            {
                "id": "tertiary",
                "label": "Third",
                "error": "Google session expired",
                "console_url": "",
            },
            {
                "id": "fourth",
                "label": "Fourth",
                "error": "Google login expired",
                "console_url": "https://tracker.jiaqiz.duckdns.org/",
            },
        ]
        items = gcp_credits._login_attention_items(accounts)
        by_id = {item["id"]: item for item in items}
        self.assertEqual(
            by_id["gcp-credits-login-secondary"]["url"],
            f"https://console.cloud.google.com/billing/{fake_billing}/credits",
        )
        self.assertEqual(
            by_id["gcp-credits-login-tertiary"]["url"],
            "https://console.cloud.google.com/billing",
        )
        self.assertEqual(
            by_id["gcp-credits-login-fourth"]["url"],
            "https://console.cloud.google.com/billing",
        )
        for item in items:
            self.assertNotIn("tracker.jiaqiz.duckdns.org", item["url"])

    def test_multi_account_combines_totals_and_formats_reports(self):
        now = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)  # 09:00 Oslo
        targets = [
            {
                "id": "primary",
                "label": "Primary",
                "url": "http://127.0.0.1:9320/credits",
                "billing_account": "01B052-8966BC-5C53DA",
                "project": "robust-helix-466315-c6",
            },
            {
                "id": "secondary",
                "label": "Second account",
                "url": "http://127.0.0.1:9322/credits",
                "billing_account": "016E86-C3A925-EEF33A",
                "project": "",
            },
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                return payload(
                    total=25.0,
                    billing_account="016E86-C3A925-EEF33A",
                    project="",
                    console_url="https://console.cloud.google.com/billing/016E86-C3A925-EEF33A/credits",
                )
            return payload(
                total=30.0,
                billing_account="01B052-8966BC-5C53DA",
                project="robust-helix-466315-c6",
            )

        state = gcp_credits.run_once(
            now=now,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=60.0,
            targets=targets,
        )
        self.assertEqual(state["total_remaining"], 55.0)
        self.assertEqual(state["currency"], "SGD")
        self.assertEqual(len(state["accounts"]), 2)
        self.assertEqual(state["errors"], [])
        self.assertTrue(state["alert"])
        self.assertEqual(len(self.sent), 1)
        alert = self.sent[0][0]
        self.assertIn("$55.00 SGD left across 2 accounts", alert)
        self.assertIn("**Primary**: $30.00 SGD remaining", alert)
        self.assertIn("**Second account**: $25.00 SGD remaining", alert)
        self.assertIn("016E86-C3A925-EEF33A/credits", alert)
        saved = gcp_credits.load_json(self.root / "gcp-credits.json", {})
        self.assertEqual(saved["total_remaining"], 55.0)
        self.assertEqual(saved["accounts"][1]["billing_account"], "016E86-C3A925-EEF33A")
        report = gcp_credits.build_daily_report(
            {
                "total_remaining": 55.0,
                "currency": "SGD",
                "accounts": state["accounts"],
            },
            60.0,
            now,
            65.0,
        )
        self.assertIn("**GCP credits daily report** — 27 Dec 2026", report)
        self.assertIn("Remaining: **$55.00 SGD**", report)
        self.assertIn("**Primary**: $30.00 SGD remaining", report)
        self.assertIn("**Second account**: $25.00 SGD remaining", report)

    def test_multi_currency_tracks_accounts_separately(self):
        now = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)
        targets = [
            {"id": "primary", "label": "Primary", "url": "http://127.0.0.1:9320/credits"},
            {"id": "secondary", "label": "Second account", "url": "http://127.0.0.1:9322/credits"},
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                return payload(
                    total=279.55,
                    currency="EUR",
                    billing_account="016E86-C3A925-EEF33A",
                    console_url="https://console.cloud.google.com/billing/016E86-C3A925-EEF33A/credits",
                )
            return payload(total=172.66, currency="SGD")

        state = gcp_credits.run_once(
            now=now,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=50.0,
            targets=targets,
        )
        self.assertFalse(state["alert"])
        self.assertIsNone(state["total_remaining"])
        self.assertEqual(state["currency"], "")
        self.assertTrue(state["mixed_currency"])
        self.assertEqual(state["totals_by_currency"], {"SGD": 172.66, "EUR": 279.55})
        self.assertEqual(state["errors"], [])
        report = gcp_credits.build_daily_report(
            {
                "total_remaining": None,
                "currency": "",
                "mixed_currency": True,
                "totals_by_currency": state["totals_by_currency"],
                "accounts": state["accounts"],
            },
            50.0,
            now,
            {"SGD": 180.0, "EUR": 280.0},
        )
        self.assertIn("€279.55 EUR", report)
        self.assertIn("**Second account**: €279.55 EUR remaining", report)
        self.assertIn("24h change:", report)
        saved = gcp_credits.load_json(self.root / "gcp-credits-history.json", [])
        self.assertEqual(saved[-1]["totals_by_currency"]["EUR"], 279.55)

    def test_mixed_currency_alerts_per_account_currency(self):
        now = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
        targets = [
            {"id": "primary", "label": "Primary", "url": "http://127.0.0.1:9320/credits"},
            {"id": "secondary", "label": "Second account", "url": "http://127.0.0.1:9322/credits"},
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                return payload(total=40.0, currency="EUR")
            return payload(total=172.66, currency="SGD")

        state = gcp_credits.run_once(
            now=now,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=100.0,
            targets=targets,
        )
        self.assertTrue(state["alert"])
        self.assertTrue(state["below_threshold"])
        self.assertIn("Second account", state["reason"])
        self.assertIn("€40.00 EUR", state["reason"])
        self.assertEqual(len(self.sent), 1)
        alert = self.sent[0][0]
        self.assertIn("1 of 2 accounts below the $100 threshold", alert)
        self.assertIn("**Primary**: $172.66 SGD remaining", alert)
        self.assertIn("⚠️ **Second account**: €40.00 EUR remaining", alert)

    def test_partial_account_failure_keeps_known_balance_without_false_alert(self):
        now = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
        targets = [
            {"id": "primary", "label": "Primary", "url": "http://127.0.0.1:9320/credits"},
            {"id": "secondary", "label": "Second account", "url": "http://127.0.0.1:9322/credits"},
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                raise RuntimeError("Google session is not signed in")
            return payload(total=40.0)

        state = gcp_credits.run_once(
            now=now,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=50.0,
            targets=targets,
        )
        self.assertFalse(state["alert"])
        self.assertEqual(self.sent, [])
        self.assertEqual(state["total_remaining"], 40.0)
        self.assertEqual(state["accounts"][0]["total_remaining"], 40.0)
        self.assertIsNone(state["accounts"][1]["total_remaining"])
        self.assertIn("Google session is not signed in", state["accounts"][1]["error"])
        self.assertTrue(any("Second account" in item for item in state["errors"]))
        self.assertIn("partial credit check", state["reason"])
        self.assertFalse((self.root / "gcp-credits-history.json").exists())

    def test_load_targets_parses_multi_account_json(self):
        old = gcp_credits.os.environ.get("GCP_CREDITS_TARGETS")
        self.addCleanup(
            lambda: gcp_credits.os.environ.__setitem__("GCP_CREDITS_TARGETS", old)
            if old is not None
            else gcp_credits.os.environ.pop("GCP_CREDITS_TARGETS", None)
        )
        gcp_credits.os.environ["GCP_CREDITS_TARGETS"] = (
            '[{"id":"primary","label":"Primary","url":"http://127.0.0.1:9320/credits"},'
            '{"id":"secondary","label":"Second account","url":"http://127.0.0.1:9322/credits"}]'
        )
        targets = gcp_credits.load_targets()
        self.assertEqual([t["id"] for t in targets], ["primary", "secondary"])
        self.assertEqual(targets[1]["label"], "Second account")

    def test_fetch_local_credits_reads_service_json(self):
        import http.server
        import json
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(handler):
                body = json.dumps(payload(total=88.5)).encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/credits"
        result = gcp_credits.fetch_credits(url=url)
        self.assertEqual(result["total_remaining"], 88.5)
        self.assertEqual(result["currency"], "SGD")

    def test_fetch_local_credits_reports_service_error(self):
        import http.server
        import json
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(handler):
                body = json.dumps({"ok": False, "error": "session expired"}).encode()
                handler.send_response(503)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/credits"
        with self.assertRaisesRegex(RuntimeError, "session expired"):
            gcp_credits.fetch_local_credits(url)

    def test_dashboard_burn_collecting_under_one_hour(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(minutes=45), 101.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 100.00", line)
        self.assertIn("exp 2027-01-21", line)
        self.assertIn("collecting", line)
        self.assertNotIn("runs out", line)
        self.assertNotIn("lasts past expiry", line)
        self.assertNotIn("/day", line)
        self.assertNotIn("est)", line)

        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=[snapshot_entry(now, 100.0)]
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("collecting", lines[0])

        lines = gcp_credits.credit_burn_lines(state, now=now, snapshots=[])
        self.assertEqual(len(lines), 1)
        self.assertIn("collecting", lines[0])

    def test_dashboard_burn_short_window_1h_to_24h_shows_estimate(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(hours=12), 105.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 100.00", line)
        self.assertIn("SGD 10.00/day (12h est)", line)
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", line)
        self.assertNotIn("collecting", line)

        exactly_one_hour = [
            snapshot_entry(now - timedelta(hours=1), 101.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=exactly_one_hour
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("SGD 24.00/day (1h est)", lines[0])
        self.assertNotIn("collecting", lines[0])

    def test_dashboard_burn_full_day_window_omits_estimate_qualifier(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(hours=24), 110.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("SGD 10.00/day", line)
        self.assertNotIn("est)", line)
        self.assertNotIn("collecting", line)

    def test_dashboard_burn_surplus_lasts_past_expiry(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=300.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 320.0),
            snapshot_entry(now, 300.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 300.00", line)
        self.assertIn("exp 2027-01-21", line)
        self.assertIn("SGD 10.00/day", line)
        self.assertNotIn("est)", line)
        self.assertIn("✓ lasts past expiry (+SGD 100.00 left)", line)

    def test_dashboard_burn_shortfall_runs_out_before_expiry(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 120.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("SGD 10.00/day", line)
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", line)

    def test_dashboard_burn_multi_expiry_uses_earliest_bucket_balance(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        earliest = now + timedelta(days=20)
        later = now + timedelta(days=300)
        account = account_entry(total=300.0, expiry="")
        account["credits"] = [
            {
                "display_name": "Early credit",
                "remaining": 100.0,
                "currency": "SGD",
                "end_time": earliest.isoformat(),
                "active": True,
            },
            {
                "display_name": "Later credit",
                "remaining": 200.0,
                "currency": "SGD",
                "end_time": later.isoformat(),
                "active": True,
            },
        ]
        state = {"accounts": [account]}
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 320.0),
            snapshot_entry(now, 300.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 300.00", line)
        self.assertIn(
            "exp 2027-01-21 (100.00, +200.00 later)", line
        )
        self.assertIn("SGD 10.00/day", line)
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", line)
        self.assertNotIn("lasts past expiry", line)

    def test_dashboard_burn_multi_expiry_surplus_uses_earliest_bucket(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        earliest = now + timedelta(days=20)
        later = now + timedelta(days=300)
        account = account_entry(total=350.0, expiry="")
        account["credits"] = [
            {
                "remaining": 300.0,
                "end_time": earliest.isoformat(),
                "active": True,
            },
            {
                "remaining": 50.0,
                "end_time": later.isoformat(),
                "active": True,
            },
        ]
        state = {"accounts": [account]}
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 370.0),
            snapshot_entry(now, 350.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn(
            "exp 2027-01-21 (300.00, +50.00 later)", line
        )
        self.assertIn("✓ lasts past expiry (+SGD 100.00 left)", line)
        self.assertNotIn("+SGD 150.00 left", line)

    def test_dashboard_burn_multi_expiry_note_sums_later_buckets(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        account = account_entry(total=170.21, expiry="")
        account["credits"] = [
            {
                "remaining": 148.46,
                "end_time": "2027-02-03T11:54:24Z",
                "active": True,
            },
            {
                "remaining": 8.84,
                "end_time": "2027-11-29T13:35:19Z",
                "active": True,
            },
            {
                "remaining": 12.91,
                "end_time": "2027-12-29T13:35:19Z",
                "active": True,
            },
        ]
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 180.21),
            snapshot_entry(now, 170.21),
        ]
        lines = gcp_credits.credit_burn_lines(
            {"accounts": [account]}, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn(
            "exp 2027-02-03 (148.46, +21.75 later)", line
        )
        self.assertIn("SGD 5.00/day", line)
        self.assertIn("⚠ runs out 2027-01-30 (4d short)", line)
        self.assertNotIn("lasts past expiry", line)

    def test_dashboard_burn_zero_balance_renders_depleted(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        account = {
            "id": "primary",
            "label": "Primary",
            "currency": "SGD",
            "total_remaining": 0.0,
            "expiry": expiry,
            "credits": [
                {
                    "remaining": 0.0,
                    "end_time": expiry,
                    "active": True,
                }
            ],
        }
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 0.0),
            snapshot_entry(now, 0.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            {"accounts": [account]}, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 0.00", line)
        self.assertIn("exp 2027-01-21", line)
        self.assertIn("depleted", line)
        self.assertNotIn("lasts past expiry", line)
        self.assertNotIn("no burn", line)
        self.assertNotIn("collecting", line)

    def test_dashboard_burn_zero_rate_and_topups(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 100.0),
            snapshot_entry(now, 100.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertIn("SGD 0.00/day", lines[0])
        self.assertIn("✓ lasts past expiry (no burn)", lines[0])

        # A top-up is ignored rather than producing negative burn; positive
        # spend between snapshots still drives the rolling burn rate.
        state = {
            "accounts": [
                account_entry(
                    total=140.0,
                    expiry=(now + timedelta(days=10)).isoformat(),
                )
            ]
        }
        snapshots = [
            snapshot_entry(now - timedelta(days=3), 100.0),
            snapshot_entry(now - timedelta(days=2), 150.0),
            snapshot_entry(now, 140.0),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertIn("SGD 3.33/day", lines[0])
        self.assertIn("lasts past expiry", lines[0])
        self.assertNotIn("no burn", lines[0])
        self.assertNotIn("SGD -", lines[0])

    def test_dashboard_burn_expired_date(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        state = {
            "accounts": [
                account_entry(
                    total=12.0,
                    expiry=(now - timedelta(days=1)).isoformat(),
                )
            ]
        }
        lines = gcp_credits.credit_burn_lines(state, now=now, snapshots=[])
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("GCP: SGD 12.00", line)
        self.assertIn("expired 2026-12-31", line)
        self.assertNotIn("lasts past expiry", line)
        self.assertNotIn("runs out", line)
        self.assertNotIn("collecting", line)

    def test_dashboard_burn_handles_missing_empty_and_corrupt_files(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {"accounts": [account_entry(total=100.0, expiry=expiry)]}
        gcp_credits.atomic_write_json(self.root / "gcp-credits.json", state)

        lines = gcp_credits.credit_burn_lines_for_state_dir(
            self.root, now=now
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("collecting", lines[0])

        snapshots_path = self.root / "gcp-credits-snapshots.json"
        snapshots_path.write_text("{not valid json", encoding="utf-8")
        lines = gcp_credits.credit_burn_lines_for_state_dir(
            self.root, now=now
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("collecting", lines[0])

        snapshots_path.write_text("", encoding="utf-8")
        lines = gcp_credits.credit_burn_lines_for_state_dir(
            self.root, now=now
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("collecting", lines[0])

        (self.root / "gcp-credits.json").write_text(
            "corrupt state", encoding="utf-8"
        )
        self.assertEqual(
            gcp_credits.credit_burn_lines_for_state_dir(self.root, now=now),
            [],
        )
        (self.root / "gcp-credits.json").write_text("", encoding="utf-8")
        self.assertEqual(
            gcp_credits.credit_burn_lines_for_state_dir(self.root, now=now),
            [],
        )

    def test_dashboard_burn_multi_account_labels_and_no_secret_leak(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        billing_code = "DEMO-BILLING-REFERENCE-0123456789ABCDEF"
        project_name = "demo-project"
        fake_email = "owner" + chr(64) + "example.invalid"
        primary = account_entry(
            total=300.0,
            expiry=expiry,
            billing_account=billing_code,
            project=project_name,
            console_url=(
                f"https://console.cloud.google.com/billing/{billing_code}"
                f"/credits?project={project_name}"
            ),
        )
        secondary = account_entry(
            account_id="secondary",
            label=billing_code,
            total=80.0,
            currency="EUR",
            expiry=expiry,
        )
        secondary["credits"][0]["display_name"] = (
            f"Credit {fake_email} {billing_code}"
        )
        unauthenticated = account_entry(
            account_id="tertiary",
            label="Third",
            total=None,
            currency="",
            expiry=None,
            error="Google session is not signed in",
        )
        state = {
            "accounts": [primary, secondary, unauthenticated],
            "billing_account": billing_code,
            "project": project_name,
        }
        snapshots = [
            snapshot_entry(now - timedelta(days=2), 320.0, "primary", "SGD"),
            snapshot_entry(now, 300.0, "primary", "SGD"),
            snapshot_entry(now - timedelta(days=2), 100.0, "secondary", "EUR"),
            snapshot_entry(now, 80.0, "secondary", "EUR"),
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=snapshots
        )
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("Primary: SGD 300.00"))
        self.assertTrue(lines[1].startswith("Secondary: EUR 80.00"))
        self.assertIn("✓ lasts past expiry (+SGD 100.00 left)", lines[0])
        self.assertIn("⚠ runs out 2027-01-09 (12d short)", lines[1])
        joined = "\n".join(lines)
        for secret in (
            billing_code,
            project_name,
            fake_email,
            "console.cloud.google.com",
            "@",
        ):
            self.assertNotIn(secret, joined)

    def test_dashboard_burn_reuses_legacy_history_schema(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        state = {
            "currency": "SGD",
            "total_remaining": 100.0,
            "accounts": [account_entry(total=100.0, expiry=expiry)],
        }
        legacy = [
            {
                "at": (now - timedelta(days=2)).isoformat(),
                "total": 120.0,
                "currency": "SGD",
            },
            {"at": now.isoformat(), "total": 100.0, "currency": "SGD"},
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=[], legacy_history=legacy
        )
        self.assertIn("SGD 10.00/day", lines[0])
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", lines[0])

        legacy_mixed = [
            {
                "at": (now - timedelta(days=2)).isoformat(),
                "currency": "MIXED",
                "totals_by_currency": {"SGD": 120.0, "EUR": 50.0},
            },
            {
                "at": now.isoformat(),
                "currency": "MIXED",
                "totals_by_currency": {"SGD": 100.0, "EUR": 50.0},
            },
        ]
        lines = gcp_credits.credit_burn_lines(
            state, now=now, snapshots=[], legacy_history=legacy_mixed
        )
        self.assertIn("SGD 10.00/day", lines[0])

    def test_partial_failure_records_per_account_snapshot_history(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expiry = (now + timedelta(days=20)).isoformat()
        targets = [
            {"id": "primary", "label": "Primary", "url": "http://localhost:9320/credits"},
            {"id": "secondary", "label": "Second account", "url": "http://localhost:9322/credits"},
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                raise RuntimeError("Google session is not signed in")
            return payload(
                total=fetch_target.total,
                credits=[
                    {
                        "display_name": "GCP Free Credit",
                        "remaining": fetch_target.total,
                        "value": fetch_target.total,
                        "currency": "SGD",
                        "end_time": expiry,
                        "active": True,
                    }
                ],
            )

        fetch_target.total = 100.0
        state = gcp_credits.run_once(
            now=now,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=50.0,
            targets=targets,
        )
        self.assertEqual(state["total_remaining"], 100.0)
        self.assertFalse((self.root / "gcp-credits-history.json").exists())
        samples = gcp_credits.load_account_snapshots(self.root)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["account_id"], "primary")
        self.assertEqual(samples[0]["total_remaining"], 100.0)

        later = now + timedelta(days=2)
        fetch_target.total = 80.0
        state = gcp_credits.run_once(
            now=later,
            fetch_fn=fetch_target,
            notify_fn=self.notify,
            threshold=50.0,
            targets=targets,
        )
        self.assertEqual(state["total_remaining"], 80.0)
        samples = gcp_credits.load_account_snapshots(self.root)
        self.assertEqual(len(samples), 2)
        self.assertEqual([sample["total_remaining"] for sample in samples], [100.0, 80.0])
        lines = gcp_credits.credit_burn_lines_for_state_dir(
            self.root, now=later
        )
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("Primary: SGD 80.00"))
        self.assertIn("SGD 10.00/day", lines[0])
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", lines[0])

    def test_account_expiry_uses_earliest_active_positive_credit(self):
        account = {
            "credits": [
                {
                    "remaining": 0,
                    "end_time": "2027-01-01T00:00:00Z",
                    "active": True,
                },
                {
                    "remaining": 5,
                    "end_time": "2027-03-01T00:00:00Z",
                    "active": True,
                },
                {
                    "remaining": 10,
                    "end_time": "2027-02-01T00:00:00Z",
                    "active": True,
                },
            ]
        }
        self.assertEqual(
            gcp_credits.account_expiry(account),
            datetime(2027, 2, 1, tzinfo=timezone.utc),
        )


if __name__ == "__main__":
    unittest.main()
