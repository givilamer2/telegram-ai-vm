import base64
import hashlib
import json
import os
import random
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


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_int(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return b"\x02" + _der_length(len(raw)) + raw


def _is_probable_prime(candidate: int, rng: random.Random) -> bool:
    if candidate < 2:
        return False
    for prime in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if candidate % prime == 0:
            return candidate == prime
    d = candidate - 1
    shifts = 0
    while d % 2 == 0:
        shifts += 1
        d //= 2
    for _ in range(10):
        base = rng.randrange(2, candidate - 1)
        value = pow(base, d, candidate)
        if value in (1, candidate - 1):
            continue
        for _ in range(shifts - 1):
            value = pow(value, 2, candidate)
            if value == candidate - 1:
                break
        else:
            return False
    return True


def _test_rsa_pem(bits: int = 512, seed: int = 42):
    rng = random.Random(seed)
    exponent = 65537
    half = bits // 2
    while True:
        p = rng.getrandbits(half) | (1 << (half - 1)) | 1
        q = rng.getrandbits(half) | (1 << (half - 1)) | 1
        if p == q:
            continue
        if not (_is_probable_prime(p, rng) and _is_probable_prime(q, rng)):
            continue
        phi = (p - 1) * (q - 1)
        if phi % exponent == 0:
            continue
        private = pow(exponent, -1, phi)
        modulus = p * q
        values = [
            0,
            modulus,
            exponent,
            private,
            p,
            q,
            private % (p - 1),
            private % (q - 1),
            pow(q, -1, p),
        ]
        pkcs1_body = b"".join(_der_int(value) for value in values)
        pkcs1 = b"\x30" + _der_length(len(pkcs1_body)) + pkcs1_body
        oid = bytes.fromhex("06092a864886f70d010101")
        algorithm = b"\x30" + _der_length(len(oid) + 2) + oid + b"\x05\x00"
        octet = b"\x04" + _der_length(len(pkcs1)) + pkcs1
        pkcs8_body = _der_int(0) + algorithm + octet
        pkcs8 = b"\x30" + _der_length(len(pkcs8_body)) + pkcs8_body
        encoded = base64.b64encode(pkcs8).decode("ascii")
        lines = [encoded[i : i + 64] for i in range(0, len(encoded), 64)]
        header = "-----BEGIN " + "PRIVATE KEY-----"
        footer = "-----END " + "PRIVATE KEY-----"
        pkcs1_encoded = base64.b64encode(pkcs1).decode("ascii")
        pkcs1_lines = [
            pkcs1_encoded[i : i + 64] for i in range(0, len(pkcs1_encoded), 64)
        ]
        pkcs1_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
        pkcs1_footer = "-----END " + "RSA PRIVATE KEY-----"
        return (
            "\n".join([header, *lines, footer]),
            "\n".join([pkcs1_header, *pkcs1_lines, pkcs1_footer]),
            modulus,
            exponent,
            private,
        )


def api_target(mode="api", **overrides):
    target = {
        "id": "primary",
        "label": "Primary",
        "mode": mode,
        "billing_account": "AAAAAA-BBBBBB-CCCCCC",
        "project": "demo-project-123456",
        "currency": "SGD",
        "bigquery": {
            "project": "demo-project-123456",
            "dataset": "billing_export",
            "table": "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC",
        },
        "grants": [
            {
                "id": "trial",
                "display_name": "GCP Free Credit",
                "value": 384.83,
                "remaining": 147.017241,
                "remaining_at": "2027-01-02T13:09:46Z",
                "start_time": "2026-11-04T08:00:00Z",
                "end_time": "2027-02-03T11:54:24Z",
                "credit_name": "Free trial credit",
            },
            {
                "id": "monthly-a",
                "display_name": "Google Developer Program premium benefit - CREDIT_TYPE_MONTHLY",
                "value": 12.83,
                "remaining": 8.839534,
                "remaining_at": "2027-01-02T13:09:46Z",
                "start_time": "2026-11-29T08:00:00Z",
                "end_time": "2027-11-29T13:35:19Z",
                "match": {
                    "id": ["monthly-a", "monthly-a-alt"],
                    "type": "CREDIT_TYPE_MONTHLY",
                },
            },
        ],
    }
    target.update(overrides)
    return target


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


class GcpCreditsApiModeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.old_state = gcp_credits.STATE_DIR
        gcp_credits.STATE_DIR = self.root
        self.addCleanup(setattr, gcp_credits, "STATE_DIR", self.old_state)
        gcp_credits._TOKEN_CACHE.clear()
        self.addCleanup(gcp_credits._TOKEN_CACHE.clear)

    def test_config_path_and_json_support_mixed_modes_and_defaults(self):
        config = {
            "version": 1,
            "mode": "scraper",
            "accounts": [
                api_target(mode="bigquery"),
                {
                    "id": "secondary",
                    "label": "Second account",
                    "mode": "scraper",
                    "url": "http://127.0.0.1:9322/credits",
                    "billing_account": "DDDDDD-EEEEEE-FFFFFF",
                    "currency": "EUR",
                },
            ],
        }
        path = self.root / "gcp-credits.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {
                "GCP_CREDITS_CONFIG_PATH": str(path),
                "GCP_CREDITS_CONFIG_JSON": "",
            },
            clear=False,
        ):
            targets = gcp_credits.load_targets()
        self.assertEqual([t["mode"] for t in targets], ["bigquery", "scraper"])
        self.assertEqual(targets[0]["bigquery"]["dataset"], "billing_export")
        self.assertEqual(len(targets[0]["grants"]), 2)
        self.assertEqual(targets[1]["url"], "http://127.0.0.1:9322/credits")

        inherited = api_target()
        inherited.pop("mode")
        with mock.patch.dict(
            os.environ,
            {
                "GCP_CREDITS_CONFIG_PATH": "",
                "GCP_CREDITS_CONFIG_JSON": json.dumps(
                    {"mode": "api", "accounts": [inherited]}
                ),
            },
            clear=False,
        ):
            targets = gcp_credits.load_targets()
        self.assertEqual(targets[0]["mode"], "api")
        self.assertEqual(targets[0]["grants"][0]["id"], "trial")

    def test_api_mode_requires_bigquery_export_and_validates_grants(self):
        target = api_target(mode="api")
        target.pop("bigquery")
        with self.assertRaisesRegex(
            RuntimeError, "public Cloud Billing and Budgets APIs do not expose"
        ):
            gcp_credits.fetch_api_credits(target)

        unsafe = api_target()
        unsafe["bigquery"]["table"] = "bad table; DROP TABLE x"
        with self.assertRaisesRegex(RuntimeError, "bigquery.table is invalid"):
            gcp_credits.fetch_api_credits(unsafe)

        missing_match = api_target()
        missing_match["grants"] = [
            {
                "id": "unmatched",
                "value": 10.0,
                "remaining_at": "2027-01-01T00:00:00Z",
                "end_time": "2027-02-01T00:00:00Z",
            }
        ]
        with self.assertRaisesRegex(RuntimeError, "match filter"):
            gcp_credits.fetch_api_credits(missing_match)

        missing_baseline = api_target()
        missing_baseline["grants"] = [
            {
                "id": "no-baseline",
                "value": 10.0,
                "match": {"name": "Free trial credit"},
            }
        ]
        with self.assertRaisesRegex(RuntimeError, "remaining_at, baseline_at"):
            gcp_credits.fetch_api_credits(missing_baseline)

    def test_authorized_user_api_mode_subtracts_bigquery_credit_usage(self):
        target = api_target(mode="api")
        calls = []

        def fake_json_request(
            url, *, token, method="GET", payload=None, headers=None, timeout=45
        ):
            calls.append(
                {
                    "url": url,
                    "method": method,
                    "payload": payload,
                    "headers": headers or {},
                    "token": token,
                }
            )
            if url == (
                "https://cloudbilling.googleapis.com/v1/billingAccounts/"
                "AAAAAA-BBBBBB-CCCCCC"
            ):
                return {
                    "name": "billingAccounts/AAAAAA-BBBBBB-CCCCCC",
                    "currencyCode": "SGD",
                    "open": True,
                }
            if url == (
                "https://bigquery.googleapis.com/bigquery/v2/projects/"
                "demo-project-123456/queries"
            ):
                return {
                    "jobComplete": True,
                    "schema": {
                        "fields": [{"name": "g0"}, {"name": "g1"}]
                    },
                    "rows": [{"f": [{"v": "10.5"}, {"v": "2.25"}]}],
                }
            raise AssertionError(f"unexpected URL: {url}")

        credentials = {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csecret",
            "refresh_token": "rtoken",
        }
        with mock.patch.dict(
            os.environ,
            {"GCP_CREDITS_ADC_JSON": json.dumps(credentials)},
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ) as token_mock, mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            side_effect=fake_json_request,
        ):
            payload = gcp_credits.fetch_api_credits(
                target, now=datetime(2027, 1, 2, 14, tzinfo=timezone.utc)
            )
            self.assertEqual(token_mock.call_count, 1)
            token_mock.reset_mock()
            second = gcp_credits.fetch_api_credits(
                target, now=datetime(2027, 1, 2, 15, tzinfo=timezone.utc)
            )
            token_mock.assert_not_called()
        self.assertEqual(token_mock.call_args, None)
        self.assertEqual(payload["currency"], "SGD")
        expected_total = round((147.017241 - 10.5) + (8.839534 - 2.25), 6)
        self.assertEqual(payload["total_remaining"], expected_total)
        self.assertEqual(second["total_remaining"], expected_total)
        credits = {credit["name"]: credit for credit in payload["credits"]}
        self.assertEqual(
            credits["trial"]["remaining"], round(147.017241 - 10.5, 6)
        )
        self.assertEqual(
            credits["monthly-a"]["remaining"], round(8.839534 - 2.25, 6)
        )
        self.assertEqual(
            credits["trial"]["end_time"], "2027-02-03T11:54:24+00:00"
        )
        self.assertEqual(
            credits["monthly-a"]["end_time"], "2027-11-29T13:35:19+00:00"
        )
        self.assertIn(
            "AAAAAA-BBBBBB-CCCCCC/credits?project=demo-project-123456",
            payload["console_url"],
        )
        billing_calls = [
            call
            for call in calls
            if call["url"].startswith(gcp_credits.CLOUD_BILLING_API_URL)
        ]
        self.assertEqual(len(billing_calls), 2)
        self.assertEqual(billing_calls[0]["method"], "GET")
        query_calls = [
            call for call in calls if call["url"].endswith("/queries")
        ]
        self.assertEqual(len(query_calls), 2)
        query_payload = query_calls[0]["payload"]
        sql = query_payload["query"]
        self.assertIn(
            "`demo-project-123456.billing_export."
            "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC`",
            sql,
        )
        self.assertIn("UNNEST(t.`credits`)", sql)
        self.assertIn("c.`name` = @p0", sql)
        self.assertIn("c.`id` IN (@p1, @p2)", sql)
        self.assertIn("c.`type` = @p3", sql)
        self.assertIn("TIMESTAMP('2027-01-02 13:09:46+00:00')", sql)
        params = query_payload["queryParameters"]
        self.assertEqual(
            [(p["name"], p["parameterValue"]["value"]) for p in params],
            [
                ("p0", "Free trial credit"),
                ("p1", "monthly-a"),
                ("p2", "monthly-a-alt"),
                ("p3", "CREDIT_TYPE_MONTHLY"),
            ],
        )
        self.assertEqual(
            query_calls[0]["headers"].get("x-goog-user-project"),
            "demo-project-123456",
        )

    def test_bigquery_job_project_uses_cross_project_query_endpoint(self):
        target = api_target(mode="bigquery")
        target["billing_account"] = ""
        target["bigquery"]["project"] = "data-project-123456"
        target["bigquery"]["job_project"] = "job-project-654321"
        calls = []

        def fake_json_request(
            url, *, token, method="GET", payload=None, headers=None, timeout=45
        ):
            calls.append(
                {
                    "url": url,
                    "method": method,
                    "payload": payload,
                    "headers": headers or {},
                }
            )
            return {
                "jobComplete": True,
                "schema": {"fields": [{"name": "g0"}, {"name": "g1"}]},
                "rows": [{"f": [{"v": "3.0"}, {"v": "1.0"}]}],
            }

        credentials = {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csecret",
            "refresh_token": "rtoken",
        }
        now = datetime(2027, 1, 2, 14, tzinfo=timezone.utc)
        with mock.patch.dict(
            os.environ,
            {"GCP_CREDITS_ADC_JSON": json.dumps(credentials)},
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ), mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            side_effect=fake_json_request,
        ):
            parsed = gcp_credits._validate_api_target(target)
            payload = gcp_credits.fetch_api_credits(target, now=now)
        self.assertEqual(parsed["bigquery"]["project"], "data-project-123456")
        self.assertEqual(parsed["bigquery"]["job_project"], "job-project-654321")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(
            calls[0]["url"],
            "https://bigquery.googleapis.com/bigquery/v2/projects/"
            "job-project-654321/queries",
        )
        sql = calls[0]["payload"]["query"]
        self.assertIn(
            "`data-project-123456.billing_export."
            "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC`",
            sql,
        )
        self.assertNotIn("`job-project-654321.", sql)
        expected_total = round(
            (147.017241 - 3.0) + (8.839534 - 1.0), 6
        )
        self.assertEqual(payload["total_remaining"], expected_total)

    def test_bigquery_job_project_defaults_to_project_when_omitted(self):
        target = api_target(mode="bigquery")
        target["billing_account"] = ""
        target["bigquery"].pop("job_project", None)
        parsed = gcp_credits._validate_api_target(target)
        self.assertEqual(parsed["bigquery"]["job_project"], "demo-project-123456")
        calls = []

        def fake_json_request(
            url, *, token, method="GET", payload=None, headers=None, timeout=45
        ):
            calls.append(
                {
                    "url": url,
                    "method": method,
                    "payload": payload,
                    "headers": headers or {},
                }
            )
            return {
                "jobComplete": True,
                "schema": {"fields": [{"name": "g0"}, {"name": "g1"}]},
                "rows": [{"f": [{"v": "0"}, {"v": "0"}]}],
            }

        with mock.patch.dict(
            os.environ,
            {
                "GCP_CREDITS_ADC_JSON": json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csecret",
                        "refresh_token": "rtoken",
                    }
                )
            },
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ), mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            side_effect=fake_json_request,
        ):
            gcp_credits.fetch_api_credits(
                target, now=datetime(2027, 1, 2, 14, tzinfo=timezone.utc)
            )
        self.assertEqual(
            calls[0]["url"],
            "https://bigquery.googleapis.com/bigquery/v2/projects/"
            "demo-project-123456/queries",
        )
        self.assertIn(
            "`demo-project-123456.billing_export."
            "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC`",
            calls[0]["payload"]["query"],
        )

    def test_bigquery_job_project_validation_rejects_invalid_values(self):
        target = api_target(mode="bigquery")
        target["bigquery"]["job_project"] = "Bad_Job_Project"
        with self.assertRaisesRegex(
            RuntimeError, "bigquery.job_project is invalid"
        ):
            gcp_credits._validate_api_target(target)
        with self.assertRaisesRegex(
            RuntimeError, "bigquery.job_project is invalid"
        ):
            gcp_credits._bigquery_query(
                "SELECT 1",
                [],
                project="demo-project-123456",
                job_project="UPPER-CASE",
                token="test-token",
            )

    def test_backfill_table_not_found_keeps_pending_state_without_login_card(
        self,
    ):
        now = datetime(2027, 1, 2, 14, tzinfo=timezone.utc)
        target = api_target(mode="bigquery")
        target["billing_account"] = ""

        def missing_table_request(
            url, *, token, method="GET", payload=None, headers=None, timeout=45
        ):
            raise gcp_credits.GcpApiError(
                "GCP API HTTP 404: Not found: Table "
                "demo-project-123456:billing_export."
                "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC was not found "
                "in location EU",
                status_code=404,
            )

        credentials = {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csecret",
            "refresh_token": "rtoken",
        }
        notify = mock.Mock(return_value=True)
        with mock.patch.dict(
            os.environ,
            {"GCP_CREDITS_ADC_JSON": json.dumps(credentials)},
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ), mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            side_effect=missing_table_request,
        ):
            with self.assertRaisesRegex(RuntimeError, "backfill pending"):
                gcp_credits.fetch_api_credits(target, now=now)
            state = gcp_credits.run_once(
                now=now,
                notify_fn=notify,
                threshold=50.0,
                targets=[target],
            )
        self.assertIsNone(state["total_remaining"])
        self.assertNotEqual(state["total_remaining"], 0.0)
        self.assertEqual(state["reason"], "bigquery export backfill pending")
        self.assertEqual(len(state["accounts"]), 1)
        account = state["accounts"][0]
        self.assertEqual(account["mode"], "bigquery")
        self.assertIsNone(account["total_remaining"])
        self.assertTrue(account.get("backfill_pending"))
        self.assertIn("backfill pending", account["error"])
        self.assertEqual(gcp_credits._login_attention_items(state["accounts"]), [])
        notify.assert_not_called()
        attention_state = gcp_credits.load_json(
            self.root / "attention.json", {}
        )
        login_ids = [
            item_id
            for item_id in (attention_state.get("items") or {})
            if str(item_id).startswith("gcp-credits-login-")
        ]
        self.assertEqual(login_ids, [])
        saved = gcp_credits.load_json(self.root / "gcp-credits.json", {})
        self.assertIsNone(saved["total_remaining"])
        self.assertEqual(saved["reason"], "bigquery export backfill pending")

    def test_api_mode_clamps_depleted_bucket_and_rejects_currency_mismatch(self):
        mismatch = api_target(mode="api", currency="EUR")
        with mock.patch.dict(
            os.environ,
            {
                "GCP_CREDITS_ADC_JSON": json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csecret",
                        "refresh_token": "rtoken",
                    }
                )
            },
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ), mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            return_value={"currencyCode": "SGD", "open": True},
        ):
            with self.assertRaisesRegex(
                RuntimeError, "configured currency does not match"
            ):
                gcp_credits.fetch_api_credits(mismatch)

        depleted = api_target(mode="bigquery")
        depleted["billing_account"] = ""
        depleted["grants"][0]["remaining"] = 5.0
        depleted["grants"][1]["remaining"] = 2.0

        def fake_query(url, *, token, method="GET", payload=None, headers=None, timeout=45):
            if not url.endswith("/queries"):
                raise AssertionError(f"unexpected URL: {url}")
            return {
                "jobComplete": True,
                "schema": {"fields": [{"name": "g0"}, {"name": "g1"}]},
                "rows": [{"f": [{"v": "8.0"}, {"v": "20.0"}]}],
            }

        with mock.patch.dict(
            os.environ,
            {
                "GCP_CREDITS_ADC_JSON": json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csecret",
                        "refresh_token": "rtoken",
                    }
                )
            },
            clear=False,
        ), mock.patch.object(
            gcp_credits,
            "_oauth_token_request",
            return_value={"access_token": "test-token", "expires_in": 3600},
        ), mock.patch.object(
            gcp_credits,
            "_gcp_json_request",
            side_effect=fake_query,
        ):
            payload = gcp_credits.fetch_api_credits(depleted)
        self.assertEqual(payload["total_remaining"], 0.0)
        self.assertEqual(
            [credit["remaining"] for credit in payload["credits"]], [0.0, 0.0]
        )

    def test_run_once_bigquery_mode_tracks_multi_expiry_burn_without_login_attention(self):
        now = datetime(2027, 1, 1, 0, tzinfo=timezone.utc)
        earliest = now + timedelta(days=20)
        later = now + timedelta(days=300)
        target = {
            "id": "primary",
            "label": "Primary",
            "mode": "bigquery",
            "billing_account": "AAAAAA-BBBBBB-CCCCCC",
            "project": "demo-project-123456",
            "currency": "SGD",
            "bigquery": {
                "project": "demo-project-123456",
                "dataset": "billing_export",
                "table": "gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC",
            },
            "grants": [
                {
                    "id": "early",
                    "display_name": "Early credit",
                    "value": 300.0,
                    "remaining": 200.0,
                    "remaining_at": now.isoformat(),
                    "end_time": earliest.isoformat(),
                    "match": {"name": "Early credit"},
                },
                {
                    "id": "later",
                    "display_name": "Later credit",
                    "value": 100.0,
                    "remaining": 50.0,
                    "remaining_at": now.isoformat(),
                    "end_time": later.isoformat(),
                    "match": {"name": "Later credit"},
                },
            ],
        }

        def fake_fetch(t, *, now=None):
            return {
                "ok": True,
                "checked_at": now.isoformat() if now else "",
                "currency": "SGD",
                "total_remaining": fake_fetch.early + fake_fetch.late,
                "credits": [
                    {
                        "name": "early",
                        "display_name": "Early credit",
                        "remaining": fake_fetch.early,
                        "value": 300.0,
                        "currency": "SGD",
                        "end_time": earliest.isoformat(),
                        "active": True,
                    },
                    {
                        "name": "later",
                        "display_name": "Later credit",
                        "remaining": fake_fetch.late,
                        "value": 100.0,
                        "currency": "SGD",
                        "end_time": later.isoformat(),
                        "active": True,
                    },
                ],
            }

        fake_fetch.early = 200.0
        fake_fetch.late = 50.0
        notify = mock.Mock(return_value=True)
        with mock.patch.object(
            gcp_credits, "fetch_api_credits", side_effect=fake_fetch
        ):
            state = gcp_credits.run_once(
                now=now,
                notify_fn=notify,
                threshold=50.0,
                targets=[target],
            )
            self.assertEqual(state["errors"], [])
            self.assertEqual(len(state["accounts"]), 1)
            self.assertEqual(state["accounts"][0]["mode"], "bigquery")
            self.assertEqual(
                gcp_credits._login_attention_items(state["accounts"]), []
            )
            later_now = now + timedelta(days=2)
            fake_fetch.early = 160.0
            fake_fetch.late = 50.0
            state = gcp_credits.run_once(
                now=later_now,
                notify_fn=notify,
                threshold=50.0,
                targets=[target],
            )
        self.assertEqual(state["errors"], [])
        self.assertEqual(state["total_remaining"], 210.0)
        lines = gcp_credits.credit_burn_lines_for_state_dir(
            self.root, now=later_now
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("GCP: SGD 210.00", lines[0])
        self.assertIn(
            "exp 2027-01-21 (160.00, +50.00 later)", lines[0]
        )
        self.assertIn("SGD 20.00/day", lines[0])
        self.assertIn("⚠ runs out 2027-01-11 (10d short)", lines[0])
        self.assertEqual(notify.call_count, 0)

    def test_login_attention_only_for_scraper_accounts(self):
        accounts = [
            {
                "id": "primary",
                "label": "Primary",
                "mode": "api",
                "error": "GCP OAuth token request failed: HTTP 400 expired session",
            },
            {
                "id": "secondary",
                "label": "Second account",
                "mode": "scraper",
                "error": "Google session is not signed in",
            },
        ]
        items = gcp_credits._login_attention_items(accounts)
        self.assertEqual(
            [item["id"] for item in items],
            ["gcp-credits-login-secondary"],
        )

    def test_service_account_jwt_signing_and_token_cache(self):
        (
            pkcs8_pem,
            pkcs1_pem,
            modulus,
            exponent,
            private,
        ) = _test_rsa_pem()
        self.assertEqual(
            gcp_credits._parse_rsa_private_key(pkcs8_pem),
            (modulus, exponent, private),
        )
        self.assertEqual(
            gcp_credits._parse_rsa_private_key(pkcs1_pem),
            (modulus, exponent, private),
        )
        credentials = {
            "type": "service_account",
            "client_email": (
                "credits-reader@demo-project-123456.iam.gserviceaccount.com"
            ),
            "private_key": pkcs8_pem,
            "private_key_id": "kid-1",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        captured = []

        def fake_oauth(form, *, token_uri=gcp_credits.GCP_OAUTH_TOKEN_URL):
            captured.append({"form": form, "token_uri": token_uri})
            return {"access_token": "sa-token", "expires_in": 3600}

        with mock.patch.dict(
            os.environ,
            {"GCP_CREDITS_ADC_JSON": json.dumps(credentials)},
            clear=False,
        ), mock.patch.object(
            gcp_credits, "_oauth_token_request", side_effect=fake_oauth
        ):
            token, cred_type = gcp_credits._get_gcp_access_token()
            cached, _ = gcp_credits._get_gcp_access_token()
        self.assertEqual(token, "sa-token")
        self.assertEqual(cached, "sa-token")
        self.assertEqual(cred_type, "service_account")
        self.assertEqual(len(captured), 1)
        self.assertEqual(
            captured[0]["token_uri"], "https://oauth2.googleapis.com/token"
        )
        form = captured[0]["form"]
        self.assertEqual(
            form["grant_type"],
            "urn:ietf:params:oauth:grant-type:jwt-bearer",
        )
        header_b64, claims_b64, signature_b64 = form["assertion"].split(".")

        def decode(segment):
            padded = segment + "=" * (-len(segment) % 4)
            return base64.urlsafe_b64decode(padded)

        header = json.loads(decode(header_b64))
        claims = json.loads(decode(claims_b64))
        signature = decode(signature_b64)
        self.assertEqual(
            header, {"alg": "RS256", "typ": "JWT", "kid": "kid-1"}
        )
        self.assertEqual(claims["iss"], credentials["client_email"])
        self.assertEqual(claims["scope"], gcp_credits.GCP_SCOPE)
        self.assertEqual(claims["aud"], "https://oauth2.googleapis.com/token")
        self.assertGreater(claims["exp"], claims["iat"])
        signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
        digest_info = bytes.fromhex(
            "3031300d060960864801650304020105000420"
        ) + hashlib.sha256(signing_input).digest()
        size = (modulus.bit_length() + 7) // 8
        encoded = (
            b"\x00\x01"
            + b"\xff" * (size - len(digest_info) - 3)
            + b"\x00"
            + digest_info
        )
        recovered = pow(
            int.from_bytes(signature, "big"), exponent, modulus
        ).to_bytes(size, "big")
        self.assertEqual(recovered, encoded)

    def test_bigquery_query_polls_incomplete_job_and_handles_pagination(self):
        calls = []

        def fake_request(
            url, *, token, method="GET", payload=None, headers=None, timeout=45
        ):
            calls.append((method, url, payload, headers))
            if method == "POST":
                return {
                    "jobComplete": False,
                    "jobReference": {
                        "jobId": "job-1",
                        "location": "EU",
                    },
                }
            if len(calls) == 2:
                return {
                    "jobComplete": True,
                    "schema": {"fields": [{"name": "g0"}]},
                    "rows": [{"f": [{"v": "1.0"}]}],
                    "pageToken": "next",
                }
            return {
                "jobComplete": True,
                "schema": {"fields": [{"name": "g0"}]},
                "rows": [{"f": [{"v": "2.0"}]}],
            }

        with mock.patch.object(
            gcp_credits, "_gcp_json_request", side_effect=fake_request
        ):
            rows = gcp_credits._bigquery_query(
                "SELECT 1",
                [],
                project="demo-project-123456",
                token="test-token",
                quota_project="demo-project-123456",
                location="EU",
            )
        self.assertEqual(rows, [{"g0": "1.0"}, {"g0": "2.0"}])
        self.assertEqual(calls[0][0], "POST")
        self.assertIn("location", calls[0][2])
        self.assertIn("location=EU", calls[1][1])
        self.assertIn("pageToken=next", calls[2][1])
        self.assertEqual(
            calls[0][3].get("x-goog-user-project"), "demo-project-123456"
        )


if __name__ == "__main__":
    unittest.main()
