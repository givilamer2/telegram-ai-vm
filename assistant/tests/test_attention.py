import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import assistant_common  # noqa: E402
import attention  # noqa: E402
import aurora_check  # noqa: E402
import calendar_alerts  # noqa: E402
import gcp_credits  # noqa: E402
import healthcheck  # noqa: E402
import horizon_news  # noqa: E402
import t3_sentinel  # noqa: E402
import watch_run  # noqa: E402


class AttentionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_upsert_resolve_clear_reconcile_and_permissions(self):
        saved = attention.upsert_item(
            {
                "id": "low",
                "category": "quota",
                "title": "GCP credits low",
                "detail": "<b>low</b>",
                "url": "https://example.com/console",
                "severity": "high",
                "source": "test",
                "notify": True,
            },
            state_dir=self.root,
            ttl=60,
        )
        self.assertEqual(saved["category"], "Quota / Health Warnings")
        self.assertEqual(saved["severity"], "urgent")
        self.assertTrue(saved["notify"])
        state_path = self.root / "attention.json"
        self.assertTrue(state_path.exists())
        self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)
        lock_path = self.root / "attention.json.lock"
        self.assertEqual(os.stat(lock_path).st_mode & 0o777, 0o600)
        self.assertEqual(len(attention.active_items(state_dir=self.root)), 1)
        self.assertTrue(
            attention.resolve_item("low", state_dir=self.root)
        )
        self.assertFalse(
            attention.resolve_item("low", state_dir=self.root)
        )
        self.assertEqual(attention.active_items(state_dir=self.root), [])

        attention.reconcile_source(
            "source-a",
            [
                {"id": "a1", "title": "A1", "severity": "normal"},
                {"id": "a2", "title": "A2", "severity": "normal"},
            ],
            state_dir=self.root,
        )
        attention.upsert_item(
            {"id": "b1", "title": "B1", "source": "source-b"},
            state_dir=self.root,
        )
        stats = attention.reconcile_source(
            "source-a",
            [{"id": "a2", "title": "A2 changed", "severity": "normal"}],
            state_dir=self.root,
        )
        self.assertEqual(stats["added"], 0)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["removed"], 1)
        remaining = {item["id"] for item in attention.active_items(state_dir=self.root)}
        self.assertEqual(remaining, {"a2", "b1"})
        self.assertEqual(
            attention.clear_items(source="source-a", state_dir=self.root), 1
        )
        self.assertEqual(
            [item["id"] for item in attention.active_items(state_dir=self.root)],
            ["b1"],
        )

        t0 = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        attention.upsert_item(
            {"id": "short", "title": "Short lived", "source": "ttl"},
            state_dir=self.root,
            now=t0,
            ttl=10,
        )
        self.assertEqual(len(attention.active_items(state_dir=self.root, now=t0)), 2)
        self.assertEqual(
            attention.active_items(
                state_dir=self.root, now=t0 + timedelta(seconds=11)
            ),
            [{"id": "b1", "category": "Updates", "title": "B1", "detail": "",
              "url": "", "severity": "normal", "source": "source-b",
              "updated_at": attention.active_items(
                  state_dir=self.root, now=t0 + timedelta(seconds=11)
              )[0]["updated_at"], "expires_at": None, "notify": False,
              "created_at": attention.active_items(
                  state_dir=self.root, now=t0 + timedelta(seconds=11)
              )[0]["created_at"], "alerted_at": None,
              "alerted_fingerprint": None}],
        )

    def test_fingerprint_dedupe_and_pending_alerts(self):
        item = attention.upsert_item(
            {
                "id": "urgent",
                "category": "Quota / Health Warnings",
                "title": "GCP credits low",
                "detail": "$40 left",
                "severity": "urgent",
                "notify": True,
                "source": "test",
            },
            state_dir=self.root,
        )
        fingerprint = attention.item_fingerprint(item)
        self.assertEqual(
            len(attention.pending_alert_items(state_dir=self.root)), 1
        )
        attention.upsert_item(
            {"id": "urgent", "detail": "$39 left"},
            state_dir=self.root,
            ttl=3600,
        )
        self.assertEqual(
            attention.item_fingerprint(
                attention.get_item("urgent", state_dir=self.root)
            ),
            fingerprint,
        )
        self.assertTrue(
            attention.mark_alerted(
                "urgent", fingerprint, state_dir=self.root
            )
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )
        attention.upsert_item(
            {"id": "urgent", "detail": "$38 left"},
            state_dir=self.root,
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )
        attention.upsert_item(
            {"id": "urgent", "title": "GCP credits very low"},
            state_dir=self.root,
        )
        self.assertEqual(
            len(attention.pending_alert_items(state_dir=self.root)), 1
        )
        normal = attention.upsert_item(
            {
                "id": "normal",
                "title": "Watch match",
                "severity": "normal",
                "notify": False,
            },
            state_dir=self.root,
        )
        self.assertNotIn(
            normal["id"],
            [
                entry["id"]
                for entry in attention.pending_alert_items(
                    state_dir=self.root
                )
            ],
        )

    def test_routine_status_detection(self):
        for text in (
            "All clear — nothing needs your attention.",
            "All green",
            "Status: OK",
            "All systems healthy",
            "Everything is healthy.",
            "No action needed.",
            "Nothing to report",
            "All clear. Updated 2027-01-01 10:00 UTC",
        ):
            self.assertTrue(attention.is_routine_status_text(text), text)
        for text in (
            "Deploy failed: check logs",
            "Can you approve the bounty?",
            "All clear — deploy failed",
            "All clear but I need input",
            "",
            "Status: integration tests failed",
        ):
            self.assertFalse(attention.is_routine_status_text(text), text)

    def test_routine_quota_reset_detection_and_action_guard(self):
        fake_email = "owner" + chr(64) + "example.invalid"
        quota_messages = [
            (
                f"♻️ Quota reset — provider-a / {fake_email} / "
                "5h: 100% → 14.2%\n"
                "Next reset: 2027-01-02 09:15 UTC "
                "(2027-01-02 10:15 Europe/Oslo)"
            ),
            (
                f"♻️ Quota reset — provider-b / {fake_email} / "
                "5h: 99.9% → 12.3%\n"
                "Next reset: 2027-01-02 09:36 UTC "
                "(2027-01-02 10:36 Europe/Oslo)"
            ),
            (
                f"♻️ Quota reset — provider-c / {fake_email} / "
                "5h: 100% → 12%\n"
                "Next reset: 2027-01-02 09:50 UTC "
                "(2027-01-02 10:50 Europe/Oslo)"
            ),
            f"Quota reset — provider-c / {fake_email} / 7d: 80% → 5%",
            "Usage reset — provider-a / 5h: 100% → 12%",
            "5h: 100% → 12%",
            "7d: 95% → 90%",
            "Next reset: 2027-01-02 09:50 UTC",
        ]
        for text in quota_messages:
            self.assertTrue(
                attention.is_routine_quota_reset_text(text), text
            )
            self.assertTrue(attention.is_routine_status_text(text), text)
            self.assertFalse(attention.is_routine_status_text(text + "?"))
        action_messages = [
            "Sign in needed for provider-a — session expired",
            "Quota reset — sign in to provider-a again",
            "Quota reset failed: re-auth required",
            "Turnstile CAPTCHA required on quota page",
            "Human verification required before quota reset",
            "Approval ready: Bounty #123",
            "GCP credit burn warning: balance low, expiring soon",
            "GCP credits exhausted — quota reset blocked until billing is added",
            "Quota exhausted — add credits or switch account",
            "Decision needed: switch provider after quota reset",
            "Quota reset — waiting on your approval",
            "Quota reset — action required",
        ]
        for text in action_messages:
            self.assertFalse(
                attention.is_routine_quota_reset_text(text), text
            )
            self.assertFalse(attention.is_routine_status_text(text), text)

    def test_routine_quota_reset_items_suppressed_and_pruned(self):
        now = datetime(2027, 1, 2, 7, 30, tzinfo=timezone.utc)
        fake_email = "owner" + chr(64) + "example.invalid"
        quota_specs = [
            ("a", "100%", "14.2%", "09:15", "10:15"),
            ("b", "99.9%", "12.3%", "09:36", "10:36"),
            ("c", "100%", "12%", "09:50", "10:50"),
        ]
        quota_items = {}
        for index, (
            name,
            before,
            after,
            utc_time,
            oslo_time,
        ) in enumerate(quota_specs, 1):
            item_id = f"notify-quota-{index}"
            quota_items[item_id] = {
                "id": item_id,
                "category": "Updates",
                "title": (
                    f"♻️ Quota reset — provider-{name} / "
                    f"{fake_email} / 5h: {before} → {after}"
                ),
                "detail": (
                    f"Next reset: 2027-01-02 {utc_time} UTC "
                    f"(2027-01-02 {oslo_time} Europe/Oslo)"
                ),
                "url": "",
                "severity": "normal",
                "source": "assistant-notify",
                "updated_at": "2027-01-02T07:12:18+00:00",
                "expires_at": "2027-01-03T05:22:29+00:00",
                "notify": False,
                "created_at": "2027-01-02T05:22:29+00:00",
                "alerted_at": "2027-01-02T06:46:33+00:00",
                "alerted_fingerprint": "abc",
            }
        real_items = {
            "gcp-credits-login-secondary": {
                "id": "gcp-credits-login-secondary",
                "category": "Logins / Human Gates",
                "title": "GCP credits sign-in needed: Second account",
                "detail": "Google session is not signed in",
                "url": "https://console.cloud.google.com/billing/x/credits",
                "severity": "urgent",
                "source": "gcp_credits:login",
                "notify": True,
            },
            "gcp-credits-low": {
                "id": "gcp-credits-low",
                "category": "Quota / Health Warnings",
                "title": "GCP credits low",
                "detail": "$40.00 SGD remaining; expiry warning",
                "url": "https://console.cloud.google.com/billing/x/credits",
                "severity": "urgent",
                "source": "gcp_credits:low",
                "notify": True,
            },
            "portal-login-example": {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "The saved login has expired",
                "url": "https://example.com/login",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": True,
            },
            "bounty-approval-123": {
                "id": "bounty-approval-123",
                "category": "Approvals / Bounty",
                "title": "Approval needed: Bounty #123",
                "detail": "ExamplePortal · $100 estimated",
                "url": "https://example.com/bounty/123",
                "severity": "urgent",
                "source": "bug_tracker",
                "portal": "ExamplePortal",
                "notify": True,
            },
            "decision-1": {
                "id": "decision-1",
                "category": "Decisions / Blockers",
                "title": "Decision needed: switch provider",
                "detail": "Choose the next account",
                "url": "https://example.com/decision",
                "severity": "urgent",
                "source": "test",
                "notify": True,
            },
            "blocker-quota-exhausted": {
                "id": "blocker-quota-exhausted",
                "category": "Quota / Health Warnings",
                "title": "Quota exhausted — add credits",
                "detail": "All windows exhausted; needs your action",
                "url": "https://example.com/billing",
                "severity": "urgent",
                "source": "test",
                "notify": True,
            },
            "quota-reset-action": {
                "id": "quota-reset-action",
                "category": "Quota / Health Warnings",
                "title": "Quota reset blocked — add credits",
                "detail": "All windows exhausted; action required",
                "url": "https://example.com/billing",
                "severity": "urgent",
                "source": "test",
                "notify": True,
            },
        }
        state_path = self.root / "attention.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "updated_at": "2027-01-02T07:12:18.424081+00:00",
                    "items": {**quota_items, **real_items},
                    "seeded_sources": ["bug_tracker"],
                }
            )
        )
        active_ids = {
            item["id"]
            for item in attention.active_items(
                state_dir=self.root, now=now
            )
        }
        self.assertEqual(active_ids, set(real_items))
        persisted = json.loads(state_path.read_text())
        self.assertEqual(set(persisted["items"]), set(real_items))

        raw_items = list(quota_items.values()) + list(real_items.values())
        cards = attention.render_dashboard_cards(
            raw_items,
            now=now,
            tracker_public_url="https://tracker.example",
            credit_lines=["Primary: SGD 170.21 · exp 2027-02-03"],
        )
        by_key = {card["key"]: card for card in cards}
        for index in range(1, 4):
            self.assertNotIn(f"item:notify-quota-{index}", by_key)
            self.assertNotIn(
                f"notify-quota-{index}",
                json.dumps(by_key),
            )
        self.assertIn("bounty_approvals", by_key)
        for item_id in real_items:
            if item_id.startswith("bounty-approval-"):
                self.assertNotIn(f"item:{item_id}", by_key)
            else:
                self.assertIn(f"item:{item_id}", by_key)
        status = by_key["status"]
        self.assertIn("7 items", status["html"])
        self.assertIn("GCP Credit Burn", status["html"])
        self.assertNotIn("Quota reset —", status["html"])
        body = attention.render_dashboard_body(raw_items)
        self.assertIn("2 items", body)
        self.assertIn("2FA login (2)", body)
        self.assertIn("GCP credits sign-in needed: Second account", body)
        self.assertNotIn("GCP credits low", body)
        self.assertNotIn("bounty", body.lower())
        self.assertNotIn("Decision needed", body)
        self.assertNotIn("Quota reset —", body)

        suppressed = attention.upsert_item(
            quota_items["notify-quota-1"],
            state_dir=self.root,
            now=now,
        )
        self.assertTrue(suppressed.get("suppressed"))
        self.assertEqual(suppressed.get("reason"), "routine_status")
        self.assertNotIn(
            "notify-quota-1",
            {
                item["id"]
                for item in attention.active_items(
                    state_dir=self.root, now=now
                )
            },
        )

        legacy_root = self.root / "legacy"
        legacy_root.mkdir()
        (legacy_root / "attention.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": {"notify-quota-1": quota_items["notify-quota-1"]},
                    "seeded_sources": [],
                }
            )
        )
        stored_real = attention.upsert_item(
            real_items["decision-1"],
            state_dir=legacy_root,
            now=now,
        )
        self.assertEqual(stored_real["id"], "decision-1")
        self.assertEqual(
            {
                item["id"]
                for item in attention.active_items(
                    state_dir=legacy_root, now=now
                )
            },
            {"decision-1"},
        )

        reconcile_root = self.root / "reconcile"
        reconcile_root.mkdir()
        stats = attention.reconcile_source(
            "assistant-notify",
            [
                quota_items["notify-quota-2"],
                {
                    "id": "notify-real-1",
                    "category": "Updates",
                    "title": "Deploy notice",
                    "detail": "Check logs",
                    "severity": "normal",
                    "notify": False,
                },
            ],
            state_dir=reconcile_root,
            now=now,
        )
        self.assertEqual(stats["suppressed"], 1)
        self.assertEqual(
            {
                item["id"]
                for item in attention.active_items(
                    state_dir=reconcile_root, now=now
                )
            },
            {"notify-real-1"},
        )

        action_root = self.root / "actions"
        action_root.mkdir()
        for item in real_items.values():
            stored = attention.upsert_item(
                item, state_dir=action_root, now=now
            )
            self.assertFalse(stored.get("suppressed"), item["id"])
        self.assertEqual(
            {
                item["id"]
                for item in attention.active_items(
                    state_dir=action_root, now=now
                )
            },
            set(real_items),
        )

    def test_dashboard_rendering_escapes_groups_and_truncates(self):
        items = [
            {
                "id": "unplanned",
                "kind": "unplanned_reset",
                "category": "Quota / Health Warnings",
                "title": "Unexpected full reset: <script>alert(1)</script> & co",
                "detail": "<b>pay</b> $1500",
                "severity": "urgent",
            },
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": 'Sign "in"',
                "detail": "Portal session expired",
                "url": "https://example.com/review?a=1&b=2",
                "severity": "critical",
            },
            {
                "id": "quota-open",
                "kind": "quota_bucket_open",
                "category": "Quota / Health Warnings",
                "title": "Meta weekly cap reset",
                "url": "javascript:alert(1)",
                "severity": "urgent",
            },
        ]
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        rendered = attention.render_dashboard_html(items, now=now)
        self.assertIn("<b>Needs your attention</b> · 3 items", rendered)
        self.assertIn("Updated 2027-01-02 03:04 UTC", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertIn("&lt;b&gt;pay&lt;/b&gt;", rendered)
        self.assertIn("https://example.com/review?a=1&amp;b=2", rendered)
        self.assertNotIn("javascript:", rendered)
        labels = [
            "Unplanned usage resets (1)",
            "2FA login (1)",
            "Quota bucket open (1)",
        ]
        order = [rendered.index(label) for label in labels]
        self.assertEqual(order, sorted(order))
        self.assertLessEqual(attention.utf16_len(rendered), 4000)
        plain = attention.render_dashboard_text(items, now=now)
        self.assertIn("Unexpected full reset", plain)
        self.assertNotIn("<b>Needs your attention</b>", plain)
        self.assertTrue(plain.startswith("Needs your attention"))

        quiet = attention.render_dashboard_html([], now=now)
        self.assertIn(attention.QUIET_MESSAGE, quiet)
        self.assertIn("Updated 2027-01-02 03:04 UTC", quiet)
        self.assertEqual(
            attention.render_dashboard_body([]), attention.QUIET_MESSAGE
        )

        first_hash = attention.dashboard_content_hash(items)
        second_hash = attention.dashboard_content_hash(list(reversed(items)))
        self.assertEqual(first_hash, second_hash)

        many = [
            {
                "id": f"item-{index}",
                "title": "Unexpected usage reset "
                + "😀" * 100
                + f" title {index}",
                "detail": "& < > " * 100,
                "url": "https://example.com/" + "a" * 300,
                "severity": "urgent",
            }
            for index in range(120)
        ]
        bounded = attention.render_dashboard_html(many, now=now)
        self.assertLessEqual(attention.utf16_len(bounded), 4000)
        self.assertIn("more item", bounded)
        self.assertNotEqual(
            attention.dashboard_content_hash(many),
            attention.dashboard_content_hash(many, max_chars=1000),
        )
        small = attention.render_dashboard_html(
            many, now=now, max_chars=1000
        )
        self.assertLessEqual(attention.utf16_len(small), 1000)
        alert = attention.render_alert_html(
            {
                "id": "x",
                "title": "Urgent <thing>",
                "detail": "d" * 1200,
                "severity": "urgent",
                "url": "https://example.com/a",
            }
        )
        self.assertLessEqual(attention.utf16_len(alert), 1000)
        self.assertIn("Urgent", alert)

    def test_dashboard_renders_compact_credit_burn_lines_and_budget(self):
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        credit_lines = [
            "Primary: SGD 170.21 · exp 2027-02-03 · SGD 1.25/day · "
            "✓ lasts past expiry (+SGD 45.20 left)",
            "Secondary: EUR 80.00 · exp 2027-01-21 · collecting",
        ]
        items = [
            {
                "id": "quota-open",
                "kind": "quota_bucket_open",
                "category": "Quota / Health Warnings",
                "title": "Meta weekly cap reset",
                "detail": "Submission open",
                "severity": "urgent",
            }
        ]
        rendered = attention.render_dashboard_html(
            items, now=now, credit_lines=credit_lines
        )
        self.assertIn("Needs your attention", rendered)
        self.assertIn("Quota bucket open (1)", rendered)
        self.assertIn("GCP Credit Burn", rendered)
        self.assertIn("Primary: SGD 170.21", rendered)
        self.assertIn("Secondary: EUR 80.00", rendered)
        self.assertLessEqual(attention.utf16_len(rendered), 4000)

        plain = attention.render_dashboard_text(
            items, now=now, credit_lines=credit_lines
        )
        self.assertIn("GCP Credit Burn", plain)
        self.assertIn("✓ lasts past expiry (+SGD 45.20 left)", plain)
        self.assertLessEqual(attention.utf16_len(plain), 4096)

        quiet_credit = attention.render_dashboard_html(
            [], now=now, credit_lines=credit_lines
        )
        self.assertIn(attention.QUIET_MESSAGE, quiet_credit)
        self.assertIn("GCP Credit Burn", quiet_credit)
        self.assertLessEqual(attention.utf16_len(quiet_credit), 4000)

        self.assertNotEqual(
            attention.dashboard_content_hash([], credit_lines=credit_lines),
            attention.dashboard_content_hash([]),
        )
        self.assertEqual(
            attention.dashboard_content_hash(items, credit_lines=credit_lines),
            attention.dashboard_content_hash(
                list(reversed(items)), credit_lines=credit_lines
            ),
        )
        changed = list(credit_lines)
        changed[0] = changed[0].replace("45.20", "10.00")
        self.assertNotEqual(
            attention.dashboard_content_hash(items, credit_lines=credit_lines),
            attention.dashboard_content_hash(items, credit_lines=changed),
        )

        many = [
            {
                "id": f"item-{index}",
                "title": "Unexpected reset "
                + "😀" * 100
                + f" title {index}",
                "detail": "& < > " * 100,
                "url": "https://example.com/" + "a" * 300,
                "severity": "urgent",
            }
            for index in range(120)
        ]
        bounded = attention.render_dashboard_html(
            many, now=now, credit_lines=credit_lines
        )
        self.assertLessEqual(attention.utf16_len(bounded), 4000)
        self.assertIn("GCP Credit Burn", bounded)
        self.assertIn("Primary: SGD 170.21", bounded)

        escaping = attention.render_dashboard_html(
            [], now=now, credit_lines=["GCP: <script>alert(1)</script> & co"]
        )
        self.assertNotIn("<script>", escaping)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", escaping)

    def test_tracker_collector_maps_approvals_and_human_gates(self):
        board = {
            "bugs": [
                {
                    "id": 7,
                    "title": "XSS in login",
                    "stage": "approve",
                    "program": "HackerOne",
                    "pay_usd": 1500,
                    "chance": 80,
                    "portal": "hackerone",
                    "verification_url": "https://example.com/verify/7",
                    "portal_url": "https://hackerone.com/reports/7",
                },
                {
                    "id": 8,
                    "title": "Other stage",
                    "stage": "ready",
                    "portal": "hackerone",
                },
                {
                    "id": 9,
                    "title": "XSS in search",
                    "stage": "approve",
                    "program": "Demo",
                    "pay_usd": 500,
                    "chance": 70,
                    "portal": "bugcrowd",
                    "verification_url": "https://example.com/verify/9",
                    "portal_url": "https://example.com/reports/9",
                },
                {
                    "id": 10,
                    "title": "Missing verification",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "bugcrowd",
                    "verification_url": "",
                },
            ],
            "portals": [
                {
                    "id": "hackerone",
                    "name": "HackerOne",
                    "open": False,
                    "url": "https://hackerone.com/",
                    "reason": "Portal login expired",
                },
                {
                    "id": "google",
                    "name": "Google",
                    "open": False,
                    "url": "https://bugs.chromium.org/",
                    "reason": "Verify your identity",
                },
                {
                    "id": "other",
                    "name": "Other",
                    "open": False,
                    "url": "https://other.example/",
                    "reason": "No submission limits recorded for this program.",
                },
                {
                    "id": "bugcrowd",
                    "name": "Bugcrowd",
                    "open": True,
                    "url": "https://bugcrowd.example/",
                    "reason": "",
                },
            ],
        }
        items = attention.tracker_attention_items(
            board, public_url="https://tracker.example"
        )
        by_id = {item["id"]: item for item in items}
        self.assertEqual(
            set(by_id),
            {
                "bounty-approval-9",
                "portal-login-hackerone",
                "portal-verify-google",
            },
        )
        self.assertEqual(
            by_id["bounty-approval-9"]["category"],
            "Approvals / Bounty",
        )
        self.assertTrue(by_id["bounty-approval-9"]["notify"])
        self.assertEqual(by_id["bounty-approval-9"]["portal"], "Bugcrowd")
        self.assertEqual(
            by_id["portal-login-hackerone"]["category"],
            "Logins / Human Gates",
        )
        self.assertIn(
            "Sign in to HackerOne",
            by_id["portal-login-hackerone"]["title"],
        )
        self.assertEqual(
            by_id["portal-verify-google"]["category"],
            "Logins / Human Gates",
        )

        stats = attention.sync_tracker_attention(
            "http://127.0.0.1:1/unused",
            state_dir=self.root,
            board=board,
            now=datetime(2027, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(stats["added"], 3)
        self.assertEqual(stats["seeded"], 3)
        self.assertEqual(
            len(attention.active_items(state_dir=self.root)), 3
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )
        state = json.loads((self.root / "attention.json").read_text())
        self.assertIn("bug_tracker", state["seeded_sources"])

        progressed = {
            "bugs": [
                {
                    "id": 11,
                    "title": "SQL injection in export",
                    "stage": "approve",
                    "program": "Demo",
                    "portal": "bugcrowd",
                    "verification_url": "https://example.com/verify/11",
                }
            ],
            "portals": board["portals"],
        }
        second = attention.sync_tracker_attention(
            "http://127.0.0.1:1/unused",
            state_dir=self.root,
            board=progressed,
            now=datetime(2027, 1, 2, 0, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(second["added"], 1)
        self.assertEqual(second["removed"], 1)
        pending = attention.pending_alert_items(state_dir=self.root)
        self.assertEqual(
            [item["id"] for item in pending], ["bounty-approval-11"]
        )
        self.assertTrue(
            attention.mark_alerted(
                "bounty-approval-11", state_dir=self.root
            )
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )
        updated = attention.sync_tracker_attention(
            "http://127.0.0.1:1/unused",
            state_dir=self.root,
            board={"bugs": [], "portals": []},
            now=datetime(2027, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(updated["removed"], 3)
        self.assertEqual(attention.active_items(state_dir=self.root), [])

    def test_tracker_readiness_filter_prunes_moved_bugs_and_seed_persists(self):
        portals = [
            {
                "id": "open",
                "name": "OpenPortal",
                "open": True,
                "url": "https://open.example/",
                "reason": "",
            },
            {
                "id": "closed",
                "name": "ClosedPortal",
                "open": False,
                "url": "https://closed.example/",
                "reason": "Report limit reached.",
            },
            {
                "id": "login",
                "name": "LoginPortal",
                "open": False,
                "url": "https://login.example/",
                "reason": "Portal login expired",
            },
        ]
        board = {
            "portals": portals,
            "bugs": [
                {
                    "id": 1,
                    "title": "Ready bug",
                    "stage": "approve",
                    "program": "One",
                    "portal": "open",
                    "verification_url": "https://example.com/verify/1",
                },
                {
                    "id": 2,
                    "title": "Closed portal bug",
                    "stage": "approve",
                    "program": "Two",
                    "portal": "closed",
                    "verification_url": "https://example.com/verify/2",
                },
                {
                    "id": 3,
                    "title": "Login portal bug",
                    "stage": "approve",
                    "program": "Three",
                    "portal": "login",
                    "verification_url": "https://example.com/verify/3",
                },
                {
                    "id": 4,
                    "title": "No verification bug",
                    "stage": "approve",
                    "program": "Four",
                    "portal": "open",
                },
            ],
        }
        items = attention.tracker_attention_items(
            board, public_url="https://tracker.example"
        )
        self.assertEqual(
            {item["id"] for item in items},
            {"bounty-approval-1", "portal-login-login"},
        )
        attention.sync_tracker_attention(
            "http://127.0.0.1:1/unused",
            state_dir=self.root,
            board=board,
            now=datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            {item["id"] for item in attention.active_items(state_dir=self.root)},
            {"bounty-approval-1", "portal-login-login"},
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )

        moved = {
            "portals": portals,
            "bugs": [
                {
                    "id": 1,
                    "title": "Ready bug",
                    "stage": "sent",
                    "program": "One",
                    "portal": "open",
                    "verification_url": "https://example.com/verify/1",
                }
            ],
        }
        stats = attention.sync_tracker_attention(
            "http://127.0.0.1:1/unused",
            state_dir=self.root,
            board=moved,
            now=datetime(2027, 1, 2, 0, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(
            [item["id"] for item in attention.active_items(state_dir=self.root)],
            ["portal-login-login"],
        )
        self.assertEqual(
            attention.pending_alert_items(state_dir=self.root), []
        )
        reloaded = attention._load_state(self.root / "attention.json")
        self.assertIn("bug_tracker", reloaded["seeded_sources"])

    def test_bounty_card_condenses_long_escaped_portals_within_cap(self):
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        items = []
        for index in range(14):
            portal = (
                f"{index:02d}&"
                + "&" * 96
                + f" Portal {index}"
            )
            items.append(
                {
                    "id": f"bounty-approval-{index}",
                    "category": "Approvals / Bounty",
                    "title": f"Approval needed: Bounty #{index}",
                    "detail": "$100 estimated",
                    "url": f"https://example.com/bounty/{index}",
                    "severity": "urgent",
                    "notify": True,
                    "portal": portal,
                }
            )
        cards = attention.render_dashboard_cards(
            items,
            now=now,
            tracker_public_url="https://tracker.example",
        )
        bounty = next(
            card for card in cards if card["key"] == "bounty_approvals"
        )
        self.assertLessEqual(
            attention.utf16_len(bounty["html"]),
            attention.DASHBOARD_MAX_CHARS,
        )
        self.assertLessEqual(attention.utf16_len(bounty["html"]), 4000)
        self.assertTrue(
            bounty["html"].startswith(
                "<b>14 bounty approvals ready</b>\n"
            )
        )
        self.assertIn("&amp;", bounty["html"])
        self.assertIn("+6 more", bounty["html"])
        self.assertEqual(
            bounty["reply_markup"]["inline_keyboard"][0][0]["text"],
            "Open tracker",
        )

    def test_render_dashboard_excludes_bounty_and_non_allowlisted_items(self):
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        non_bounty = {
            "id": "approve-manual",
            "category": "Approvals / Bounty",
            "title": "Manual approval",
            "detail": "Other work",
            "severity": "urgent",
        }
        empty = attention.render_dashboard_html([non_bounty], now=now)
        self.assertIn("All clear", empty)
        self.assertNotIn("Manual approval", empty)

        one = {
            "id": "bounty-approval-1",
            "category": "Approvals / Bounty",
            "title": "Approval needed: Bounty #1",
            "detail": "$500 estimated",
            "severity": "urgent",
            "notify": True,
            "portal": "Bugcrowd",
        }
        single = attention.render_dashboard_html(
            [one, non_bounty], now=now
        )
        self.assertIn("All clear", single)
        self.assertNotIn("bounty approval", single.lower())
        self.assertNotIn("Approval needed", single)

        many = [
            {
                "id": f"bounty-approval-{index}",
                "category": "Approvals / Bounty",
                "title": f"Approval needed: Bounty #{index}",
                "detail": "$100 estimated",
                "severity": "urgent",
                "portal": "Bugcrowd",
                "notify": True,
            }
            for index in range(10, 15)
        ]
        rendered = attention.render_dashboard_html(many, now=now)
        self.assertIn("All clear", rendered)
        self.assertNotIn("bounty", rendered.lower())
        for item in many:
            self.assertNotIn(item["title"], rendered)

        allowed_login = {
            "id": "portal-login-example",
            "category": "Logins / Human Gates",
            "title": "Sign in to Example BBP",
            "detail": "The saved login has expired",
            "url": "https://example.com/login",
            "severity": "urgent",
            "source": "bug_tracker",
        }
        allowed_reset = {
            "id": "unplanned-1",
            "kind": "unplanned_reset",
            "category": "Quota / Health Warnings",
            "title": "Unexpected full reset",
            "detail": "Needs inspection",
            "severity": "urgent",
        }
        allowed_open = {
            "id": "quota-open-1",
            "kind": "quota_bucket_open",
            "category": "Quota / Health Warnings",
            "title": "Meta weekly cap reset",
            "detail": "Opened for submission",
            "url": "https://bugbounty.meta.com/",
            "severity": "urgent",
        }
        mixed = attention.render_dashboard_html(
            [one, non_bounty, allowed_login, allowed_reset, allowed_open],
            now=now,
            notice="Cleared 2 messages; skipped 1 older than 48h (Telegram 48-hour delete limit).",
        )
        self.assertIn("3 items", mixed)
        self.assertIn("2FA login (1)", mixed)
        self.assertIn("Unplanned usage resets (1)", mixed)
        self.assertIn("Quota bucket open (1)", mixed)
        self.assertNotIn("approval needed", mixed.lower())
        self.assertNotIn("bugcrowd", mixed.lower())
        self.assertNotIn("$500", mixed)
        self.assertNotIn("Manual approval", mixed)
        self.assertIn("48h", mixed)
        self.assertLessEqual(attention.utf16_len(mixed), 4000)
        self.assertEqual(
            attention.dashboard_content_hash(
                [allowed_login, allowed_reset, allowed_open]
            ),
            attention.dashboard_content_hash(
                [allowed_open, allowed_login, allowed_reset]
            ),
        )

    def test_render_dashboard_cards_status_bounty_and_item_buttons(self):
        now = datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc)
        credit_lines = [
            "Primary: SGD 170.21 · exp 2027-02-03 · collecting"
        ]
        bounty_items = []
        for index in range(17):
            if index < 10:
                portal = "Portal Alpha"
            elif index == 10:
                portal = "Portal Beta"
            else:
                portal = "Portal Gamma"
            bounty_items.append(
                {
                    "id": f"bounty-approval-{index}",
                    "category": "Approvals / Bounty",
                    "title": f"Approval needed: Bounty #{index}",
                    "detail": "$100 estimated",
                    "url": f"https://example.com/bounty/{index}",
                    "severity": "urgent",
                    "notify": True,
                    "portal": portal,
                }
            )
        fake_email = "owner" + chr(64) + "example.invalid"
        billing_ref = "-".join(["DEMOAA", "DEMOBB", "DEMOCC"])
        login_item = {
            "id": "portal-login-example",
            "category": "Logins / Human Gates",
            "title": "Sign in to Example BBP",
            "detail": f"Session expired; contact {fake_email}",
            "url": "https://example.com/login?a=1&b=2",
            "severity": "urgent",
            "source": "bug_tracker",
            "notify": True,
        }
        blocker_item = {
            "id": "blocker-1",
            "category": "Decisions / Blockers",
            "title": "Waiting on <b>&</b>",
            "detail": f"Blocked ref {billing_ref} <script>alert(1)</script>",
            "url": "https://example.com/blocker",
            "severity": "warning",
            "source": "test",
            "notify": False,
        }
        notify_item = {
            "id": "notify-warning-1",
            "category": "Updates",
            "title": f"Deploy notice — codex / {fake_email}",
            "detail": "Check logs for details",
            "url": "",
            "severity": "normal",
            "source": "assistant-notify",
            "notify": False,
        }
        long_id = "long-item-" + "x" * 190
        long_item = {
            "id": long_id,
            "category": "Quota / Health Warnings",
            "title": "Long id warning",
            "detail": "Still one card",
            "url": "https://example.com/warn",
            "severity": "info",
            "source": "test",
            "notify": False,
        }
        items = bounty_items + [
            login_item,
            blocker_item,
            notify_item,
            long_item,
        ]
        cards = attention.render_dashboard_cards(
            items,
            now=now,
            tracker_public_url="https://tracker.example",
            credit_lines=credit_lines,
        )
        by_key = {card["key"]: card for card in cards}
        self.assertEqual(
            list(by_key),
            [
                "status",
                "bounty_approvals",
                "item:portal-login-example",
                "item:blocker-1",
                f"item:{long_id}",
                "item:notify-warning-1",
            ],
        )
        for item in bounty_items:
            self.assertNotIn(f"item:{item['id']}", by_key)
        self.assertEqual(len(cards), 6)

        status = by_key["status"]
        self.assertEqual(status["kind"], "status")
        self.assertIn("Needs your attention", status["html"])
        self.assertIn("21 items", status["html"])
        self.assertIn("GCP Credit Burn", status["html"])
        self.assertIn("Primary: SGD 170.21", status["html"])
        self.assertIn("Updated 2027-01-02 03:04 UTC", status["html"])
        refresh = status["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(refresh["text"], "Refresh")
        self.assertEqual(
            refresh["callback_data"], attention.CARD_REFRESH_CALLBACK
        )
        self.assertLessEqual(
            attention.callback_data_bytes(refresh["callback_data"]), 64
        )
        stable_body = status["html"].rsplit("\n\n", 1)[0]
        self.assertEqual(
            status["content_hash"],
            attention.dashboard_card_hash(
                stable_body,
                status["reply_markup"],
            ),
        )

        bounty = by_key["bounty_approvals"]
        self.assertEqual(bounty["kind"], "bounty_approvals")
        self.assertEqual(
            bounty["html"],
            "<b>17 bounty approvals ready</b>\n"
            "Portal Alpha 10 · Portal Beta 1 · Portal Gamma 6",
        )
        self.assertEqual(
            bounty["reply_markup"]["inline_keyboard"][0],
            [{"text": "Open tracker", "url": "https://tracker.example"}],
        )

        login_card = by_key["item:portal-login-example"]
        self.assertIn("Sign in to Example BBP", login_card["html"])
        self.assertIn("Urgent", login_card["html"])
        self.assertNotIn(fake_email, login_card["html"])
        self.assertIn("[email redacted]", login_card["html"])
        login_buttons = login_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            login_buttons[0],
            {"text": "Sign in", "url": "https://example.com/login?a=1&b=2"},
        )
        self.assertEqual(login_buttons[1]["text"], "Done")
        self.assertTrue(
            login_buttons[1]["callback_data"].startswith("att:d:")
        )
        self.assertLessEqual(
            attention.callback_data_bytes(login_buttons[1]["callback_data"]),
            64,
        )

        blocker_card = by_key["item:blocker-1"]
        self.assertIn("&lt;b&gt;&amp;&lt;/b&gt;", blocker_card["html"])
        self.assertNotIn("<script>", blocker_card["html"])
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", blocker_card["html"])
        self.assertNotIn(billing_ref, blocker_card["html"])
        self.assertIn("[billing redacted]", blocker_card["html"])
        blocker_buttons = blocker_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            blocker_buttons[0],
            {"text": "Open", "url": "https://example.com/blocker"},
        )
        self.assertEqual(blocker_buttons[1]["text"], "Done")

        notify_card = by_key["item:notify-warning-1"]
        self.assertNotIn(fake_email, notify_card["html"])
        self.assertIn("[email redacted]", notify_card["html"])
        notify_buttons = notify_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(len(notify_buttons), 1)
        self.assertEqual(notify_buttons[0]["text"], "Dismiss")
        self.assertTrue(
            notify_buttons[0]["callback_data"].startswith("att:d:")
        )

        long_card = by_key[f"item:{long_id}"]
        long_buttons = long_card["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(long_buttons[0]["text"], "Open")
        self.assertEqual(long_buttons[1]["text"], "Dismiss")
        self.assertLessEqual(
            attention.callback_data_bytes(long_buttons[1]["callback_data"]),
            64,
        )
        self.assertEqual(len(long_card["token"]), attention.CARD_TOKEN_LENGTH)
        self.assertEqual(
            attention.item_callback_token(long_id),
            long_card["token"],
        )
        self.assertNotEqual(
            attention.item_callback_token("a"),
            attention.item_callback_token("b"),
        )

        # The content hash includes the inline keyboard markup.
        changed_markup = {
            "inline_keyboard": [
                [{"text": "Open tracker", "url": "https://other.example"}]
            ]
        }
        self.assertNotEqual(
            attention.dashboard_card_hash(bounty["html"], changed_markup),
            bounty["content_hash"],
        )
        self.assertEqual(
            attention.dashboard_card_hash(bounty["html"], bounty["reply_markup"]),
            bounty["content_hash"],
        )

        quiet = attention.render_dashboard_cards(
            [], now=now, credit_lines=credit_lines
        )
        self.assertEqual(len(quiet), 1)
        self.assertIn(attention.QUIET_MESSAGE, quiet[0]["html"])
        self.assertIn("GCP Credit Burn", quiet[0]["html"])

    def test_dismissal_fingerprint_tracks_content_changes(self):
        base = {
            "id": "portal-login-example",
            "category": "Logins / Human Gates",
            "title": "Sign in to Example",
            "detail": "Session expired",
            "url": "https://example.com/login",
            "severity": "urgent",
            "source": "bug_tracker",
            "notify": True,
            "updated_at": "2027-01-01T00:00:00+00:00",
        }
        first = attention.dismissal_fingerprint(base)
        moved_only = dict(base, updated_at="2027-01-02T00:00:00+00:00")
        self.assertEqual(first, attention.dismissal_fingerprint(moved_only))
        self.assertEqual(len(first), 32)
        for field, value in (
            ("title", "Sign in to Other"),
            ("detail", "Session expired again"),
            ("url", "https://example.com/other"),
            ("severity", "warning"),
            ("portal", "Example Portal"),
        ):
            self.assertNotEqual(
                first,
                attention.dismissal_fingerprint(dict(base, **{field: value})),
                field,
            )

    def test_cli_notify_and_clear_helpers(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                [
                    "notify",
                    "--state-dir",
                    str(self.root),
                    "--json",
                    "All clear",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("suppressed", out.getvalue())
        self.assertFalse((self.root / "attention.json").exists())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                [
                    "notify",
                    "--state-dir",
                    str(self.root),
                    "--priority",
                    "urgent",
                    "--json",
                    "Urgent action needed",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["severity"], "urgent")
        self.assertTrue(payload["notify"])
        self.assertIsNotNone(payload["expires_at"])
        self.assertIn(
            "Urgent action needed",
            [item["title"] for item in attention.active_items(state_dir=self.root)],
        )
        self.assertEqual(
            attention.main(
                ["clear", "--state-dir", str(self.root), "--all"]
            ),
            0,
        )
        self.assertEqual(attention.active_items(state_dir=self.root), [])

    def test_cli_notify_suppresses_routine_quota_reset(self):
        fake_email = "owner" + chr(64) + "example.invalid"
        message = (
            f"♻️ Quota reset — provider-a / {fake_email} / "
            "5h: 100% → 14.2%\n"
            "Next reset: 2027-01-02 09:15 UTC "
            "(2027-01-02 10:15 Europe/Oslo)"
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                ["notify", "--state-dir", str(self.root), "--json", message]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["suppressed"])
        self.assertEqual(payload["reason"], "routine_status")
        self.assertFalse((self.root / "attention.json").exists())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                [
                    "notify",
                    "--state-dir",
                    str(self.root),
                    "--json",
                    "--title",
                    (
                        f"Quota reset — provider-b / {fake_email} / "
                        "5h: 100% → 12%"
                    ),
                    "--detail",
                    "Next reset: 2027-01-02 09:50 UTC",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["suppressed"])
        self.assertFalse((self.root / "attention.json").exists())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                [
                    "notify",
                    "--state-dir",
                    str(self.root),
                    "--json",
                    (
                        f"Quota reset — sign in needed for provider-a / "
                        f"{fake_email}"
                    ),
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertNotIn("suppressed", payload)
        self.assertIn("sign in needed", payload["title"])
        self.assertEqual(
            len(attention.active_items(state_dir=self.root)), 1
        )

    def test_common_notify_uses_attention_store_and_suppresses_noise(self):
        self.assertTrue(
            assistant_common.notify(
                "Deploy failed",
                priority="urgent",
                state_dir=self.root,
            )
        )
        items = attention.active_items(state_dir=self.root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Deploy failed")
        self.assertTrue(items[0]["notify"])
        self.assertIsNotNone(items[0]["expires_at"])

        self.assertTrue(
            assistant_common.notify(
                "All clear — nothing needs your attention.",
                priority="normal",
                state_dir=self.root,
            )
        )
        self.assertEqual(len(attention.active_items(state_dir=self.root)), 1)

    def test_proactive_job_failure_items_suppressed_pruned_and_not_rendered(self):
        now = datetime(2027, 1, 2, 8, 0, tzinfo=timezone.utc)
        proactive_failure = {
            "id": "proactive-job-github_issues",
            "category": "Quota / Health Warnings",
            "title": "Proactive job failed: github_issues",
            "detail": (
                'GitHub issue search returned HTTP 403: '
                '{"documentation_url": "https://docs.github.com/rate-limits", '
                '"message": "secondary rate limit"}'
            ),
            "url": "",
            "severity": "warning",
            "source": "proactive:jobs",
            "notify": False,
        }
        warning_titled = {
            "id": "external-warning",
            "category": "Quota / Health Warnings",
            "title": "Warning: Proactive job failed: calendar_sync",
            "detail": "raw body",
            "url": "",
            "severity": "warning",
            "source": "external",
            "notify": False,
        }
        login_item = {
            "id": "login-example",
            "category": "Logins / Human Gates",
            "title": "Sign in to Example BBP",
            "detail": "Session expired",
            "url": "https://example.com/login",
            "severity": "urgent",
            "source": "test",
            "notify": True,
        }
        bounty_item = {
            "id": "bounty-approval-1",
            "category": "Approvals / Bounty",
            "title": "Approval needed: Bounty #1",
            "detail": "DemoPortal · $100 estimated",
            "url": "https://example.com/bounty/1",
            "severity": "urgent",
            "source": "test",
            "portal": "DemoPortal",
            "notify": True,
        }
        state_path = self.root / "attention.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": {
                        item["id"]: item
                        for item in (
                            proactive_failure,
                            warning_titled,
                            login_item,
                            bounty_item,
                        )
                    },
                }
            ),
            encoding="utf-8",
        )
        active = attention.active_items(state_dir=self.root, now=now)
        self.assertEqual(
            {item["id"] for item in active},
            {"login-example", "bounty-approval-1"},
        )
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(persisted["items"]),
            {"login-example", "bounty-approval-1"},
        )

        cards = attention.render_dashboard_cards(
            [proactive_failure, warning_titled, login_item, bounty_item],
            now=now,
            tracker_public_url="https://tracker.example",
        )
        by_key = {card["key"]: card for card in cards}
        self.assertNotIn("item:proactive-job-github_issues", by_key)
        self.assertNotIn("item:external-warning", by_key)
        self.assertIn("item:login-example", by_key)
        self.assertIn("bounty_approvals", by_key)
        self.assertIn("2 items", by_key["status"]["html"])
        rendered = json.dumps(cards)
        self.assertNotIn("Proactive job failed", rendered)
        self.assertNotIn("documentation_url", rendered)
        self.assertNotIn("raw body", rendered)

        suppressed = attention.upsert_item(
            proactive_failure,
            state_dir=self.root,
            now=now,
            ttl=3600,
        )
        self.assertTrue(suppressed.get("suppressed"))
        self.assertEqual(
            suppressed.get("reason"), "internal_proactive_failure"
        )
        self.assertNotIn(
            "proactive-job-github_issues",
            json.loads(state_path.read_text(encoding="utf-8"))["items"],
        )
        stats = attention.reconcile_source(
            "proactive:jobs",
            [proactive_failure],
            state_dir=self.root,
            now=now,
        )
        self.assertEqual(stats["suppressed"], 1)
        self.assertEqual(stats["count"], 0)
        self.assertEqual(
            {item["id"] for item in attention.active_items(state_dir=self.root, now=now)},
            {"login-example", "bounty-approval-1"},
        )
        long_probe = (
            "Warning: Proactive job failed: github_issues\n"
            + "x" * 400
            + "?"
        )
        self.assertTrue(attention.is_routine_status_text(long_probe))

    def test_login_card_url_resolution_never_uses_tracker(self):
        now = datetime(2027, 1, 2, 8, 0, tzinfo=timezone.utc)
        tracker = "https://tracker.jiaqiz.duckdns.org"
        fake_billing = "demo-billing"
        real_console = (
            f"https://console.cloud.google.com/billing/{fake_billing}/credits"
        )
        base_items = [
            {
                "id": "portal-login-google",
                "category": "Logins / Human Gates",
                "title": "Sign in to Google BBP",
                "detail": "The saved login has expired.",
                "url": f"{tracker}/",
                "severity": "urgent",
                "source": "bug_tracker",
                "portal": "Google BBP",
                "notify": True,
            },
            {
                "id": "gcp-credits-login-secondary",
                "category": "Logins / Human Gates",
                "title": "GCP credits sign-in needed: Second account",
                "detail": "Google session is not signed in",
                "url": "",
                "severity": "urgent",
                "source": "gcp_credits:login",
                "notify": True,
            },
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "Session expired",
                "url": "https://example.com/login?a=1&b=2",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": True,
            },
            {
                "id": "bounty-approval-1",
                "category": "Approvals / Bounty",
                "title": "Approval needed: Bounty #1",
                "detail": "DemoPortal · $100 estimated",
                "url": "https://example.com/bounty/1",
                "severity": "urgent",
                "source": "bug_tracker",
                "portal": "DemoPortal",
                "notify": True,
            },
        ]
        cards = attention.render_dashboard_cards(
            base_items, now=now, tracker_public_url=tracker
        )
        by_key = {card["key"]: card for card in cards}
        google_buttons = by_key["item:portal-login-google"][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            google_buttons[0],
            {"text": "Sign in", "url": "https://bughunters.google.com/"},
        )
        gcp_buttons = by_key["item:gcp-credits-login-secondary"][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            gcp_buttons[0],
            {
                "text": "Sign in",
                "url": "https://console.cloud.google.com/billing",
            },
        )
        example_buttons = by_key["item:portal-login-example"][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            example_buttons[0],
            {
                "text": "Sign in",
                "url": "https://example.com/login?a=1&b=2",
            },
        )
        bounty_buttons = by_key["bounty_approvals"][
            "reply_markup"
        ]["inline_keyboard"][0]
        self.assertEqual(
            bounty_buttons[0],
            {"text": "Open tracker", "url": tracker},
        )

        with_real_console = []
        for item in base_items:
            copy = dict(item)
            if copy["id"] == "gcp-credits-login-secondary":
                copy["url"] = real_console
            if copy["id"] == "portal-login-google":
                copy["url"] = "https://bugs.chromium.org/"
            with_real_console.append(copy)
        cards = attention.render_dashboard_cards(
            with_real_console, now=now, tracker_public_url=tracker
        )
        by_key = {card["key"]: card for card in cards}
        self.assertEqual(
            by_key["item:gcp-credits-login-secondary"]["reply_markup"][
                "inline_keyboard"
            ][0][0],
            {"text": "Sign in", "url": real_console},
        )
        self.assertEqual(
            by_key["item:portal-login-google"]["reply_markup"][
                "inline_keyboard"
            ][0][0],
            {"text": "Sign in", "url": "https://bugs.chromium.org/"},
        )

    def test_tracker_login_portal_urls_prefer_metadata_and_public_fallbacks(self):
        board = {
            "bugs": [],
            "portals": [
                {
                    "id": "google",
                    "name": "Google BBP",
                    "open": True,
                    "url": None,
                    "reason": "The saved login has expired. Sign in again.",
                },
                {
                    "id": "unknown",
                    "name": "Unknown BBP",
                    "open": True,
                    "url": "",
                    "reason": "Portal login expired",
                },
                {
                    "id": "real",
                    "name": "Real BBP",
                    "open": True,
                    "url": "https://real.example/",
                    "reason": "Portal login expired",
                },
            ],
        }
        items = attention.tracker_attention_items(
            board, public_url="https://tracker.example"
        )
        by_id = {item["id"]: item for item in items}
        self.assertEqual(
            by_id["portal-login-google"]["url"],
            "https://bughunters.google.com/",
        )
        self.assertEqual(by_id["portal-login-unknown"]["url"], "")
        self.assertEqual(
            by_id["portal-login-real"]["url"], "https://real.example/"
        )

        tracker_metadata_board = {
            "bugs": [],
            "portals": [
                {
                    "id": "google",
                    "name": "Google BBP",
                    "open": True,
                    "url": "https://tracker.jiaqiz.duckdns.org/",
                    "reason": "The saved login has expired.",
                }
            ],
        }
        items = attention.tracker_attention_items(
            tracker_metadata_board,
            public_url="https://tracker.jiaqiz.duckdns.org",
        )
        self.assertEqual(
            items[0]["url"], "https://bughunters.google.com/"
        )

    def test_cli_notify_suppresses_proactive_job_failure(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = attention.main(
                [
                    "notify",
                    "--state-dir",
                    str(self.root),
                    "--json",
                    (
                        "Warning: Proactive job failed: github_issues\n"
                        "GitHub issue search returned HTTP 403: secondary rate limit"
                    ),
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["suppressed"])
        self.assertEqual(
            payload["reason"], "internal_proactive_failure"
        )
        self.assertFalse((self.root / "attention.json").exists())


class TelegramAttentionClassifierTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_classifier_allowlist_matches_all_three_categories(self):
        cases = [
            (
                {
                    "id": "a1",
                    "kind": "unplanned_reset",
                    "title": "Quota anomaly observed",
                },
                "unplanned_reset",
            ),
            (
                {
                    "id": "a2",
                    "type": "usage_reset_anomaly",
                    "title": "Provider window changed",
                },
                "unplanned_reset",
            ),
            (
                {
                    "id": "a3",
                    "category": "Unplanned usage reset",
                    "title": "Unexpected full reset",
                },
                "unplanned_reset",
            ),
            (
                {"id": "a4", "title": "Unplanned reset on provider-a"},
                "unplanned_reset",
            ),
            (
                {"id": "a5", "title": "Unexpected reset detected"},
                "unplanned_reset",
            ),
            (
                {
                    "id": "a6",
                    "title": "Provider-b",
                    "detail": "Unexpected full reset at 09:00 UTC",
                },
                "unplanned_reset",
            ),
            (
                {"id": "a7", "title": "Unplanned usage reset needs review"},
                "unplanned_reset",
            ),
            (
                {"id": "a8", "title": "Usage reset anomaly"},
                "unplanned_reset",
            ),
            (
                {
                    "id": "gcp-credits-login-secondary",
                    "category": "Logins / Human Gates",
                    "title": "GCP credits sign-in needed: Second account",
                    "detail": "Google session is not signed in",
                    "source": "gcp_credits:login",
                },
                "login_2fa",
            ),
            (
                {
                    "id": "portal-login-google",
                    "category": "Logins / Human Gates",
                    "title": "Sign in to Google BBP",
                    "detail": "The saved login has expired.",
                    "source": "bug_tracker",
                },
                "login_2fa",
            ),
            (
                {"id": "b2", "title": "2FA code required"},
                "login_2fa",
            ),
            (
                {"id": "b3", "title": "Two-factor authentication pending"},
                "login_2fa",
            ),
            (
                {"id": "b4", "title": "MFA verification needed"},
                "login_2fa",
            ),
            (
                {"id": "b5", "title": "Portal login required"},
                "login_2fa",
            ),
            (
                {"id": "b6", "title": "Sign in to portal again"},
                "login_2fa",
            ),
            (
                {"id": "b7", "title": "Re-auth needed for billing"},
                "login_2fa",
            ),
            (
                {"id": "b8", "title": "Session expired"},
                "login_2fa",
            ),
            (
                {"id": "b9", "title": "Solve CAPTCHA to continue"},
                "login_2fa",
            ),
            (
                {"id": "b10", "title": "Cloudflare Turnstile gate"},
                "login_2fa",
            ),
            (
                {"id": "b11", "title": "Verify you are human"},
                "login_2fa",
            ),
            (
                {
                    "id": "portal-verify-example",
                    "category": "Logins / Human Gates",
                    "title": "Verify ID for Example",
                    "detail": "Human gate required",
                },
                "login_2fa",
            ),
            (
                {
                    "id": "c1",
                    "kind": "quota_bucket_open",
                    "title": "Submission window changed",
                },
                "quota_bucket_open",
            ),
            (
                {
                    "id": "c2",
                    "type": "bucket_open",
                    "title": "Weekly capacity restored",
                },
                "quota_bucket_open",
            ),
            (
                {
                    "id": "c3",
                    "category": "submission_slot_open",
                    "title": "Daily capacity restored",
                },
                "quota_bucket_open",
            ),
            (
                {"id": "c4", "kind": "cap_reset", "title": "Meta BBP"},
                "quota_bucket_open",
            ),
            (
                {"id": "c5", "title": "Quota bucket opened up for submission"},
                "quota_bucket_open",
            ),
            (
                {"id": "c6", "title": "Bucket opened for submission"},
                "quota_bucket_open",
            ),
            (
                {"id": "c7", "title": "Submission slot opened"},
                "quota_bucket_open",
            ),
            (
                {"id": "c8", "title": "Meta weekly cap reset"},
                "quota_bucket_open",
            ),
            (
                {"id": "c9", "title": "HackerOne Trial Pool slot opened"},
                "quota_bucket_open",
            ),
            (
                {"id": "c10", "title": "Bugcrowd daily slot reopened"},
                "quota_bucket_open",
            ),
            (
                {"id": "c11", "title": "Daily slot open for submissions"},
                "quota_bucket_open",
            ),
        ]
        for item, expected in cases:
            with self.subTest(item=item.get("id")):
                self.assertEqual(
                    attention.classify_telegram_attention_category(item),
                    expected,
                )

    def test_classifier_rejects_routine_quota_reset_timers(self):
        fake_email = "owner" + chr(64) + "example.invalid"
        routine_items = [
            {
                "id": "r1",
                "category": "Updates",
                "title": (
                    f"♻️ Quota reset — provider-a / {fake_email} / "
                    "5h: 100% → 14.2%"
                ),
                "detail": "Next reset: 2027-01-02 09:15 UTC",
                "severity": "urgent",
                "source": "assistant-notify",
            },
            {
                "id": "r2",
                "category": "Quota / Health Warnings",
                "title": "Quota reset",
                "detail": "Next reset: 2027-01-02 09:15 UTC",
                "severity": "urgent",
            },
            {
                "id": "r3",
                "title": "Next reset: 2027-01-02 09:15 UTC",
                "severity": "urgent",
            },
            {
                "id": "r4",
                "title": (
                    f"Quota reset — provider-b / {fake_email} / "
                    "7d: 80% → 5%"
                ),
                "detail": "Next reset: 2027-01-02 09:50 UTC",
                "severity": "normal",
            },
            {
                "id": "r5",
                "title": "Weekly quota reset in 2h",
                "detail": "5h: 100% → 14.2%",
                "severity": "urgent",
            },
            {
                "id": "r6",
                "title": "Daily usage timer 80% used",
                "detail": "resets at 09:00 UTC",
                "severity": "urgent",
            },
        ]
        for item in routine_items:
            with self.subTest(item=item["id"]):
                self.assertIsNone(
                    attention.classify_telegram_attention_category(item)
                )

    def test_classifier_rejects_bounty_proactive_error_and_generic_items(self):
        excluded_items = [
            {
                "id": "bounty-approval-1",
                "category": "Approvals / Bounty",
                "title": "Approval needed: Bounty #1",
                "detail": "Bugcrowd · $500 estimated",
                "severity": "urgent",
                "notify": True,
                "portal": "Bugcrowd",
            },
            {
                "id": "approvals-backlog",
                "category": "Approvals / Bounty",
                "title": "Bounty approvals pending",
                "severity": "urgent",
            },
            {
                "id": "proactive-job-github_issues",
                "category": "Quota / Health Warnings",
                "title": "Proactive job failed: github_issues (HTTP 403)",
                "detail": "raw JSON error body",
                "severity": "urgent",
                "source": "proactive:jobs",
            },
            {
                "id": "raw-error",
                "category": "Updates",
                "title": "HTTP 403 Forbidden",
                "detail": "{\"message\":\"Forbidden\"}",
                "severity": "urgent",
            },
            {
                "id": "login-error",
                "category": "Logins / Human Gates",
                "title": "Login failed: HTTP 403 Forbidden",
                "detail": "raw JSON error",
                "severity": "urgent",
            },
            {
                "id": "generic-fyi",
                "category": "Updates",
                "title": "Aurora window Kp 5",
                "detail": "Looks nice tonight",
                "severity": "normal",
            },
            {
                "id": "gcp-credits-low",
                "category": "Quota / Health Warnings",
                "title": "GCP credits low",
                "detail": "$40.00 SGD remaining",
                "severity": "urgent",
                "source": "gcp_credits:low",
            },
            {
                "id": "decision-1",
                "category": "Decisions / Blockers",
                "title": "Decision needed: switch provider",
                "detail": "Choose the next account",
                "severity": "urgent",
            },
            {
                "id": "calendar-1",
                "category": "Reminders / Calendar",
                "title": "Dentist in 10 min",
                "severity": "urgent",
            },
        ]
        for item in excluded_items:
            with self.subTest(item=item["id"]):
                self.assertIsNone(
                    attention.classify_telegram_attention_category(item)
                )

    def test_filter_preserves_attention_store_items_but_dashboard_hides_them(
        self,
    ):
        provider = attention.AttentionStore(self.root / "attention.json")
        allowed = provider.upsert(
            {
                "id": "gcp-credits-login-secondary",
                "category": "Logins / Human Gates",
                "title": "GCP credits sign-in needed: Second account",
                "detail": "Google session is not signed in",
                "url": "",
                "severity": "urgent",
                "source": "gcp_credits:login",
                "notify": True,
            }
        )
        kind_item = provider.upsert(
            {
                "id": "anomaly-1",
                "kind": "unplanned_reset",
                "category": "Quota / Health Warnings",
                "title": "Provider window changed unexpectedly",
                "detail": "Needs inspection",
                "severity": "urgent",
                "source": "test",
                "notify": True,
            }
        )
        self.assertEqual(kind_item.get("kind"), "unplanned_reset")
        bounty = provider.upsert(
            {
                "id": "bounty-approval-9",
                "category": "Approvals / Bounty",
                "title": "Approval needed: Bounty #9",
                "detail": "Meta · $100 estimated",
                "severity": "urgent",
                "source": "bug_tracker",
                "notify": True,
            }
        )
        generic = provider.upsert(
            {
                "id": "fyi-1",
                "category": "Updates",
                "title": "Aurora window Kp 5",
                "detail": "FYI",
                "severity": "urgent",
                "source": "test",
                "notify": True,
            }
        )
        stored_ids = {item["id"] for item in provider.active_items()}
        self.assertEqual(
            stored_ids,
            {
                "gcp-credits-login-secondary",
                "anomaly-1",
                "bounty-approval-9",
                "fyi-1",
            },
        )
        filtered = attention.filter_telegram_attention_items(
            provider.active_items()
        )
        self.assertEqual(
            {item["id"] for item in filtered},
            {"gcp-credits-login-secondary", "anomaly-1"},
        )
        self.assertEqual(
            attention.classify_telegram_attention_category(kind_item),
            "unplanned_reset",
        )
        self.assertIsNone(
            attention.classify_telegram_attention_category(bounty)
        )
        self.assertIsNone(
            attention.classify_telegram_attention_category(generic)
        )

    def test_dashboard_renders_real_login_links_never_tracker_fallback(self):
        now = datetime(2027, 1, 2, 8, 0, tzinfo=timezone.utc)
        tracker = "https://tracker.jiaqiz.duckdns.org"
        items = [
            {
                "id": "portal-login-google",
                "category": "Logins / Human Gates",
                "title": "Sign in to Google BBP",
                "detail": "The saved login has expired.",
                "url": f"{tracker}/",
                "severity": "urgent",
                "source": "bug_tracker",
                "portal": "Google BBP",
            },
            {
                "id": "gcp-credits-login-secondary",
                "category": "Logins / Human Gates",
                "title": "GCP credits sign-in needed: Second account",
                "detail": "Google session is not signed in",
                "url": "",
                "severity": "urgent",
                "source": "gcp_credits:login",
            },
            {
                "id": "portal-login-example",
                "category": "Logins / Human Gates",
                "title": "Sign in to Example BBP",
                "detail": "Session expired",
                "url": "https://example.com/login?a=1&b=2",
                "severity": "urgent",
                "source": "bug_tracker",
            },
            {
                "id": "bounty-approval-1",
                "category": "Approvals / Bounty",
                "title": "Approval needed: Bounty #1",
                "detail": "DemoPortal · $100 estimated",
                "url": "https://example.com/bounty/1",
                "severity": "urgent",
                "source": "bug_tracker",
            },
        ]
        rendered = attention.render_dashboard_html(
            items, now=now, tracker_public_url=tracker
        )
        self.assertIn("3 items", rendered)
        self.assertIn("2FA login (3)", rendered)
        self.assertIn('href="https://bughunters.google.com/"', rendered)
        self.assertIn(
            'href="https://console.cloud.google.com/billing"', rendered
        )
        self.assertIn(
            'href="https://example.com/login?a=1&amp;b=2"', rendered
        )
        self.assertIn(">Sign in</a>", rendered)
        self.assertNotIn(tracker, rendered)
        self.assertNotIn("Approval needed", rendered)

        with_real_console = dict(items[1])
        with_real_console["url"] = (
            "https://console.cloud.google.com/billing/DEMO/credits"
        )
        rendered_real = attention.render_dashboard_html(
            [with_real_console], now=now, tracker_public_url=tracker
        )
        self.assertIn(
            'href="https://console.cloud.google.com/billing/DEMO/credits"',
            rendered_real,
        )
        self.assertNotIn(tracker, rendered_real)

        alert = attention.render_alert_html(
            items[0], tracker_public_url=tracker
        )
        self.assertIn('href="https://bughunters.google.com/"', alert)
        self.assertNotIn(tracker, alert)


class ProducerAttentionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def patch_state(self, module):
        old = module.STATE_DIR
        module.STATE_DIR = self.root
        self.addCleanup(setattr, module, "STATE_DIR", old)

    def test_sentinel_reconciles_threads_and_outbox_items(self):
        self.patch_state(t3_sentinel)
        now = datetime(2027, 1, 2, 12, tzinfo=timezone.utc)
        db = t3_sentinel.open_db(self.root / "sentinel.db")
        self.addCleanup(db.close)
        outbox = []
        acked = []
        threads = [
            {
                "threadId": "t-wait",
                "title": "Waiting build",
                "status": "waiting",
                "blockedOnThreadWait": True,
                "updatedAt": now.isoformat(),
                "link": "https://app.t3.codes/threads/t-wait",
            },
            {
                "threadId": "t-pending",
                "title": "Question task",
                "status": "running",
                "pendingRequestCount": 2,
                "updatedAt": now.isoformat(),
            },
            {
                "threadId": "t-failed",
                "title": "Recent failure",
                "status": "failed",
                "updatedAt": (now - timedelta(hours=1)).isoformat(),
            },
            {
                "threadId": "t-old-failed",
                "title": "Old failure",
                "status": "failed",
                "updatedAt": (now - timedelta(hours=48)).isoformat(),
            },
            {
                "threadId": "t-done",
                "title": "Done task",
                "status": "completed",
                "updatedAt": now.isoformat(),
            },
            {
                "threadId": "t-interrupted",
                "title": "Interrupted task",
                "status": "interrupted",
                "updatedAt": now.isoformat(),
            },
        ]

        def query(verb):
            if verb == "threads":
                return list(threads)
            if verb.startswith("thread "):
                return {
                    "thread": threads[0],
                    "messages": [{"role": "assistant", "text": "Need input"}],
                }
            if verb == "outbox":
                return list(outbox)
            if verb.startswith("outbox-ack "):
                acked.append(verb)
                return {"ok": True}
            raise AssertionError(verb)

        outbox.extend(
            [
                {
                    "name": "finding.json",
                    "payload": {
                        "kind": "bug_found",
                        "bug_id": 7,
                        "title": "XSS in login",
                        "target": "HackerOne",
                        "severity": "critical",
                        "priority": "urgent",
                        "status": "submitted",
                        "evidence": "hackerone/submitted/0007-test/report.md",
                        "submission_url": "https://hackerone.com/reports/7",
                        "text": "Bug #7 XSS",
                    },
                },
                {
                    "name": "watch.json",
                    "payload": {
                        "title": "Watch result",
                        "text": "Price dropped",
                        "priority": "normal",
                    },
                },
                {
                    "name": "draft.json",
                    "payload": {
                        "kind": "bug_found",
                        "status": "verified",
                        "evidence": "hackerone/claimable/0008-x/report.md",
                    },
                },
            ]
        )
        stats = t3_sentinel.run_once(
            db=db, query_fn=query, now=now, baseline=False
        )
        self.assertEqual(stats["errors"], 0)
        items = {
            item["id"]: item
            for item in attention.active_items(state_dir=self.root, now=now)
        }
        self.assertIn("thread-t-wait", items)
        self.assertIn("thread-t-pending", items)
        self.assertIn("thread-t-failed", items)
        self.assertNotIn("thread-t-old-failed", items)
        self.assertNotIn("thread-t-done", items)
        self.assertNotIn("thread-t-interrupted", items)
        self.assertEqual(
            items["thread-t-wait"]["category"], "Decisions / Blockers"
        )
        self.assertTrue(items["thread-t-wait"]["notify"])
        self.assertEqual(
            items["outbox-bug-7"]["category"], "Approvals / Bounty"
        )
        self.assertTrue(items["outbox-bug-7"]["notify"])
        self.assertEqual(
            items["outbox-bug-7"]["url"],
            "https://hackerone.com/reports/7",
        )
        self.assertIn("outbox-watch.json", items)
        self.assertFalse(items["outbox-watch.json"]["notify"])
        self.assertNotIn("outbox-draft.json", items)
        self.assertEqual(
            acked,
            [
                "outbox-ack finding.json",
                "outbox-ack watch.json",
                "outbox-ack draft.json",
            ],
        )

        threads[:] = [threads[-2], threads[-1]]
        outbox.clear()
        t3_sentinel.run_once(
            db=db, query_fn=query, now=now + timedelta(minutes=1), baseline=False
        )
        remaining_ids = {
            item["id"]
            for item in attention.active_items(
                state_dir=self.root, now=now + timedelta(minutes=1)
            )
        }
        self.assertNotIn("thread-t-wait", remaining_ids)
        self.assertNotIn("thread-t-pending", remaining_ids)
        self.assertNotIn("thread-t-failed", remaining_ids)

    def test_gcp_attention_items_and_daily_suppression(self):
        self.patch_state(gcp_credits)
        now = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)

        def payload(total=40.0, currency="SGD", **overrides):
            data = {
                "ok": True,
                "checked_at": now.isoformat(),
                "currency": currency,
                "total_remaining": total,
                "credits": [],
                "console_url": "https://console.cloud.google.com/billing/x/credits",
            }
            data.update(overrides)
            return data

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GCP_CREDITS_DAILY_REPORT", None)
            state = gcp_credits.run_once(
                now=now,
                fetch_fn=lambda: payload(total=40.0),
                threshold=50.0,
            )
        self.assertFalse(state["report_sent"])
        items = attention.active_items(state_dir=self.root)
        self.assertEqual(len(items), 1)
        low = items[0]
        self.assertEqual(low["id"], "gcp-credits-low")
        self.assertEqual(low["title"], "GCP credits low")
        self.assertEqual(low["category"], "Quota / Health Warnings")
        self.assertTrue(low["notify"])
        self.assertIn("$40.00 SGD", low["detail"])
        self.assertIn("console.cloud.google.com", low["url"])

        gcp_credits.run_once(
            now=now + timedelta(hours=1),
            fetch_fn=lambda: payload(total=100.0),
            threshold=50.0,
        )
        self.assertEqual(attention.active_items(state_dir=self.root), [])

        targets = [
            {"id": "primary", "label": "Primary", "url": "http://127.0.0.1:9320/credits"},
            {"id": "secondary", "label": "Second account", "url": "http://127.0.0.1:9322/credits"},
        ]

        def fetch_target(target):
            if target["id"] == "secondary":
                raise RuntimeError(
                    "Google session is not signed in; sign in on the gcp-credits Chrome profile"
                )
            return payload(total=120.0)

        gcp_credits.run_once(
            now=now + timedelta(hours=2),
            fetch_fn=fetch_target,
            targets=targets,
            threshold=50.0,
        )
        items = attention.active_items(state_dir=self.root)
        self.assertEqual(
            [item["id"] for item in items],
            ["gcp-credits-login-secondary"],
        )
        login = items[0]
        self.assertEqual(login["category"], "Logins / Human Gates")
        self.assertTrue(login["notify"])
        self.assertIn("Second account", login["title"])

        gcp_credits.run_once(
            now=now + timedelta(hours=3),
            fetch_fn=lambda target: payload(total=120.0),
            targets=targets,
            threshold=50.0,
        )
        self.assertEqual(attention.active_items(state_dir=self.root), [])

    def test_calendar_watch_aurora_and_health_attention(self):
        self.patch_state(calendar_alerts)
        self.patch_state(watch_run)
        self.patch_state(aurora_check)
        self.patch_state(healthcheck)
        now = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)
        (self.root / "calendar.json").write_text(
            json.dumps(
                {
                    "events": [
                        {
                            "uid": "e1",
                            "summary": "Dentist",
                            "start": (now + timedelta(minutes=10)).isoformat(),
                            "all_day": False,
                            "location": "Clinic",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        calendar_alerts.run_once(now=now)
        items = attention.active_items(state_dir=self.root, now=now)
        self.assertEqual(items[0]["category"], "Reminders / Calendar")
        self.assertEqual(items[0]["title"], "Dentist")
        self.assertTrue(items[0]["notify"])
        self.assertIn("Clinic", items[0]["detail"])
        self.assertIsNotNone(items[0]["expires_at"])
        calendar_alerts.run_once(
            now=now + timedelta(hours=2)
        )
        self.assertFalse(
            any(
                item["category"] == "Reminders / Calendar"
                for item in attention.active_items(
                    state_dir=self.root, now=now + timedelta(hours=2)
                )
            )
        )

        rss = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Big Deal on Camera</title><link>https://shop/camera</link>
<guid>item-1</guid><description>A great discount</description></item>
</channel></rss>
"""
        spec = {
            "id": "rss-deal",
            "source": {"type": "rss", "url": "https://example/rss"},
            "condition": {"operator": "contains", "value": "deal"},
            "cooldown_minutes": 30,
            "message": "{title} {link}",
        }
        watch_run.run_once(
            specs=[spec], fetch_fn=lambda url, headers=None: rss
        )
        watch_items = [
            item
            for item in attention.active_items(state_dir=self.root)
            if item["category"] == "Updates"
        ]
        self.assertEqual(len(watch_items), 1)
        self.assertTrue(watch_items[0]["id"].startswith("watch-rss-deal-"))
        self.assertFalse(watch_items[0]["notify"])
        self.assertIn("Big Deal", watch_items[0]["detail"])
        self.assertIsNotNone(watch_items[0]["expires_at"])

        def fetch_json(url):
            if "met.no" in url:
                return {
                    "properties": {
                        "timeseries": [
                            {
                                "data": {
                                    "instant": {
                                        "details": {"cloud_area_fraction": 10}
                                    }
                                }
                            }
                        ]
                    }
                }
            if "forecast" in url:
                return [{"time_tag": now.isoformat(), "kp": 5}]
            if "noaa-planetary-k-index.json" in url:
                return [{"time_tag": "2026-11-30T21:00:00", "Kp": 5}]
            return {}

        aurora_now = datetime(2026, 11, 30, 22, tzinfo=timezone.utc)
        aurora_check.run_once(now=aurora_now, fetch_json=fetch_json)
        aurora_item = attention.get_item(
            "aurora-window", state_dir=self.root, now=aurora_now
        )
        self.assertIsNotNone(aurora_item)
        self.assertEqual(aurora_item["category"], "Updates")
        self.assertFalse(aurora_item["notify"])
        aurora_check.run_once(now=aurora_now, fetch_json=fetch_json)
        self.assertIsNone(
            attention.get_item(
                "aurora-window", state_dir=self.root, now=aurora_now
            )
        )

        failures = [
            {"name": "state_dir", "ok": False, "detail": "not writable"}
        ]
        with mock.patch.object(healthcheck, "check", return_value=failures):
            self.assertEqual(healthcheck.main(["--notify"]), 1)
        health_item = attention.get_item(
            "assistant-health", state_dir=self.root
        )
        self.assertIsNotNone(health_item)
        self.assertEqual(
            health_item["category"], "Quota / Health Warnings"
        )
        self.assertTrue(health_item["notify"])
        with mock.patch.object(healthcheck, "check", return_value=[]):
            self.assertEqual(healthcheck.main([]), 0)
        self.assertIsNone(
            attention.get_item("assistant-health", state_dir=self.root)
        )

    def test_horizon_news_suppressed_by_default_and_opt_in(self):
        summary_dir = self.root / "summaries"
        state_dir = self.root / "state"
        summary_dir.mkdir()
        digest = summary_dir / "horizon-2026-12-27-en.md"
        digest.write_text(
            "# Horizon Daily - 2026-12-27\n\n"
            "### [OpenAI news](https://example.com/first) ⭐️ 9.0/10\n",
            encoding="utf-8",
        )
        now = datetime(2026, 12, 27, 20, tzinfo=timezone.utc)
        sent = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HORIZON_NEWS_TELEGRAM", None)
            result = horizon_news.run_once(
                summary_directory=summary_dir,
                state_directory=state_dir,
                now=now,
                send_fn=lambda text, entities: sent.append(text)
                or {"message_id": 1},
            )
        self.assertFalse(result["sent"])
        self.assertEqual(result["reason"], "suppressed")
        self.assertEqual(sent, [])
        self.assertFalse((state_dir / horizon_news.STATE_FILE).exists())
        with mock.patch.dict(
            os.environ, {"HORIZON_NEWS_TELEGRAM": "1"}
        ):
            result = horizon_news.run_once(
                summary_directory=summary_dir,
                state_directory=state_dir,
                now=now,
                send_fn=lambda text, entities: sent.append(text)
                or {"message_id": 2},
            )
        self.assertTrue(result["sent"])
        self.assertEqual(len(sent), 1)

    def test_assistant_notify_shell_routes_to_attention_store(self):
        script = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "assistant-notify"
        )
        env = dict(os.environ)
        env["ATTENTION_STATE_FILE"] = str(self.root / "attention.json")
        env["ASSISTANT_STATE_DIR"] = str(self.root)
        env.pop("ASSISTANT_NOTIFY_MODE", None)
        env.pop("ASSISTANT_NOTIFY_DIRECT", None)
        result = subprocess.run(
            [str(script)],
            input="",
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 2)
        result = subprocess.run(
            [str(script), "Pay invoice tomorrow", "--priority", "urgent"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        items = attention.active_items(state_dir=self.root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Pay invoice tomorrow")
        self.assertTrue(items[0]["notify"])

    def test_assistant_notify_shell_suppresses_routine_quota_reset(self):
        script = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "assistant-notify"
        )
        fake_email = "owner" + chr(64) + "example.invalid"
        message = (
            f"♻️ Quota reset — provider-a / {fake_email} / "
            "5h: 100% → 14.2%\n"
            "Next reset: 2027-01-02 09:15 UTC "
            "(2027-01-02 10:15 Europe/Oslo)"
        )
        env = dict(os.environ)
        env["ATTENTION_STATE_FILE"] = str(self.root / "attention.json")
        env["ASSISTANT_STATE_DIR"] = str(self.root)
        env.pop("ASSISTANT_NOTIFY_MODE", None)
        env.pop("ASSISTANT_NOTIFY_DIRECT", None)
        result = subprocess.run(
            [str(script), message],
            input="",
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "attention.json").exists())
        self.assertEqual(attention.active_items(state_dir=self.root), [])


if __name__ == "__main__":
    unittest.main()
