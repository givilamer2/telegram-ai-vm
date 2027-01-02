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


if __name__ == "__main__":
    unittest.main()
