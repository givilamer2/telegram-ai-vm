import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import completed_issues  # noqa: E402


def search_item(number, closed_at, *, reason="completed", title=None, repo="givilamer2/telegram-ai-vm"):
    return {
        "number": number,
        "title": title or f"Issue {number}",
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "closed_at": closed_at,
        "created_at": "2026-12-27T18:00:00Z",
        "state_reason": reason,
        "user": {"login": "givilamer2"},
        "labels": [{"name": "dashboard"}],
    }


class CompletedIssuesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.now = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)

    def test_build_query_targets_completed_issues_from_account(self):
        since = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        query = completed_issues.build_query("givilamer2", since)
        self.assertEqual(
            query,
            "author:givilamer2 is:issue is:closed reason:completed "
            "closed:>=2026-11-27T20:00:00Z",
        )

    def test_fetches_filters_sorts_and_limits_completed_issues(self):
        payload = {
            "total_count": 6,
            "items": [
                search_item(1, "2026-12-27T18:10:00Z", title="Oldest"),
                search_item(2, "2026-12-27T19:30:00Z", title="Newest"),
                search_item(3, "2026-12-27T19:00:00Z", reason="not_planned"),
                search_item(4, "2026-10-01T10:00:00Z", title="Too old"),
                {
                    **search_item(5, "2026-12-27T19:45:00Z"),
                    "pull_request": {"url": "https://api.github.com/repos/x/y/pulls/5"},
                },
                {
                    **search_item(6, "2026-12-27T19:50:00Z"),
                    "html_url": "javascript:alert(1)",
                },
            ],
        }
        calls = []

        def search_fn(query, page=1):
            calls.append((query, page))
            return payload

        state = completed_issues.fetch_completed_issues(
            login="givilamer2",
            days=30,
            limit=2,
            now=self.now,
            search_fn=search_fn,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("author:givilamer2", calls[0][0])
        self.assertEqual(calls[0][1], 1)
        self.assertEqual(state["login"], "givilamer2")
        self.assertEqual(state["window_days"], 30)
        self.assertEqual(state["total_count"], 6)
        self.assertEqual(state["checked_at"], "2026-12-27T20:00:00+00:00")
        self.assertEqual([issue["number"] for issue in state["issues"]], [2, 1])
        newest = state["issues"][0]
        self.assertEqual(newest["title"], "Newest")
        self.assertEqual(newest["repository"], "givilamer2/telegram-ai-vm")
        self.assertEqual(newest["closed_at"], "2026-12-27T19:30:00+00:00")
        self.assertEqual(newest["author"], "givilamer2")
        self.assertEqual(newest["labels"], ["dashboard"])

    def test_fetches_all_pages_without_default_truncation(self):
        first_page = [
            search_item(index, "2026-12-27T18:00:00Z")
            for index in range(1, 101)
        ]
        second_page = [search_item(101, "2026-12-27T19:00:00Z", title="Newest")]
        pages = []

        def search_fn(query, page=1):
            pages.append(page)
            if page == 1:
                return {"total_count": 101, "items": first_page}
            return {"total_count": 101, "items": second_page}

        state = completed_issues.fetch_completed_issues(
            login="givilamer2",
            days=30,
            now=self.now,
            search_fn=search_fn,
        )
        self.assertEqual(pages, [1, 2])
        self.assertEqual(len(state["issues"]), 101)
        self.assertEqual(state["issues"][0]["title"], "Newest")
        self.assertEqual(state["total_count"], 101)

    def test_missing_token_is_an_error(self):
        old = completed_issues.github_token
        completed_issues.github_token = lambda: ""
        self.addCleanup(setattr, completed_issues, "github_token", old)
        with self.assertRaises(RuntimeError) as ctx:
            completed_issues.fetch_completed_issues(now=self.now)
        self.assertIn("GitHub token is not configured", str(ctx.exception))

    def test_run_once_writes_state_file(self):
        state = {
            "checked_at": self.now.isoformat(),
            "login": "givilamer2",
            "window_days": 30,
            "total_count": 1,
            "issues": [
                {
                    "number": 9,
                    "title": "Completed issue",
                    "url": "https://github.com/givilamer2/telegram-ai-vm/issues/9",
                    "repository": "givilamer2/telegram-ai-vm",
                    "closed_at": "2026-12-27T19:49:29+00:00",
                }
            ],
        }
        saved = completed_issues.run_once(
            fetch_fn=lambda: state,
            state_dir=self.root,
        )
        self.assertEqual(saved["login"], "givilamer2")
        path = self.root / "completed-issues.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), state)

    def test_run_once_dry_run_does_not_write(self):
        completed_issues.run_once(
            fetch_fn=lambda: {"issues": [], "login": "givilamer2"},
            state_dir=self.root,
            dry_run=True,
        )
        self.assertFalse((self.root / "completed-issues.json").exists())

    def test_http_search_parses_secondary_rate_limit_headers(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        reset_at = int(now.timestamp()) + 300
        body = json.dumps(
            {
                "documentation_url": "https://docs.github.com/rate-limits",
                "message": (
                    "You have exceeded a secondary rate limit. "
                    "Please wait a few minutes before you try again."
                ),
            }
        ).encode()
        error = urllib.error.HTTPError(
            completed_issues.SEARCH_URL,
            403,
            "Forbidden",
            {
                "Retry-After": "120",
                "X-RateLimit-Reset": str(reset_at),
            },
            io.BytesIO(body),
        )
        with mock.patch.object(
            completed_issues.urllib.request,
            "urlopen",
            side_effect=error,
        ):
            with self.assertRaises(
                completed_issues.GitHubIssueSearchError
            ) as ctx:
                completed_issues._http_search(
                    "author:givilamer2 is:issue", "test-token", now=now
                )
        exc = ctx.exception
        self.assertEqual(exc.status_code, 403)
        self.assertTrue(exc.rate_limited)
        self.assertTrue(exc.retryable)
        self.assertEqual(exc.retry_after_seconds, 120.0)
        self.assertEqual(exc.rate_limit_reset_seconds, 300.0)
        self.assertIn("secondary rate limit", str(exc))
        self.assertNotIn("documentation_url", str(exc))
        self.assertNotIn("free-pro-team", str(exc))

    def test_http_search_sends_if_none_match_and_handles_304(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        captured = {}

        class FakeResponse:
            status = 200
            headers = {"ETag": '"v2"'}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"total_count": 0, "items": []}).encode()

        def fake_urlopen(request, timeout=0):
            captured["headers"] = dict(request.header_items())
            return FakeResponse()

        with mock.patch.object(
            completed_issues.urllib.request,
            "urlopen",
            side_effect=fake_urlopen,
        ):
            payload, meta = completed_issues._http_search(
                "q", "test-token", etag='"v1"', now=now
            )
        self.assertEqual(captured["headers"].get("If-none-match"), '"v1"')
        self.assertEqual(payload["total_count"], 0)
        self.assertEqual(meta["etag"], '"v2"')
        self.assertFalse(meta["not_modified"])

        not_modified = urllib.error.HTTPError(
            completed_issues.SEARCH_URL,
            304,
            "Not Modified",
            {"ETag": '"v1"'},
            io.BytesIO(b""),
        )
        with mock.patch.object(
            completed_issues.urllib.request,
            "urlopen",
            side_effect=not_modified,
        ):
            payload, meta = completed_issues._http_search(
                "q", "test-token", etag='"v1"', now=now
            )
        self.assertIsNone(payload)
        self.assertTrue(meta["not_modified"])
        self.assertEqual(meta["status_code"], 304)
        self.assertEqual(meta["etag"], '"v1"')

    def test_run_once_persists_rate_limit_cooldown_across_restarts(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        first = completed_issues.GitHubIssueSearchError(
            "GitHub issue search returned HTTP 403: secondary rate limit",
            status_code=403,
            retry_after_seconds=120.0,
            rate_limit_reset_seconds=300.0,
            rate_limited=True,
            retryable=True,
        )
        calls = []

        def fake_search(*args, **kwargs):
            calls.append((args, kwargs))
            raise first

        env = {
            "GITHUB_ISSUES_SEARCH_SPACING_SECONDS": "0",
            "GITHUB_ISSUES_MIN_REFRESH_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(
            completed_issues, "github_token", return_value="test-token"
        ), mock.patch.object(
            completed_issues, "_http_search", side_effect=fake_search
        ), mock.patch.object(
            completed_issues.random, "uniform", return_value=1.0
        ):
            with self.assertRaises(completed_issues.GitHubIssueSearchError):
                completed_issues.run_once(
                    now=now, state_dir=self.root
                )
            self.assertEqual(len(calls), 1)
            search_state = completed_issues.load_search_state(self.root)
            self.assertEqual(search_state["consecutive_failures"], 1)
            self.assertEqual(search_state["last_status_code"], 403)
            self.assertEqual(search_state["last_retry_after_seconds"], 120.0)
            self.assertEqual(
                completed_issues.parse_datetime(
                    search_state["cooldown_until"]
                ),
                now.replace(tzinfo=timezone.utc)
                + completed_issues.timedelta(seconds=300),
            )
            # A restarted worker inside the cooldown must not hit GitHub.
            with self.assertRaises(
                completed_issues.GitHubIssueSearchError
            ) as ctx:
                completed_issues.run_once(
                    now=now + completed_issues.timedelta(seconds=60),
                    state_dir=self.root,
                )
            self.assertEqual(len(calls), 1)
            self.assertIn("cooling down", str(ctx.exception))
            self.assertEqual(ctx.exception.backoff_seconds, 240.0)
            self.assertEqual(ctx.exception.status_code, 403)
            # After the cooldown we try again; a headerless failure backs
            # off exponentially beyond the first attempt.
            second = completed_issues.GitHubIssueSearchError(
                "GitHub issue search returned HTTP 429: too many requests",
                status_code=429,
                rate_limited=True,
                retryable=True,
            )
            calls.clear()
            with mock.patch.object(
                completed_issues,
                "_http_search",
                side_effect=lambda *a, **k: (_ for _ in ()).throw(
                    second
                ),
            ):
                retry_time = now + completed_issues.timedelta(seconds=301)
                with self.assertRaises(
                    completed_issues.GitHubIssueSearchError
                ):
                    completed_issues.run_once(
                        now=retry_time, state_dir=self.root
                    )
                state_after = completed_issues.load_search_state(self.root)
                self.assertEqual(state_after["consecutive_failures"], 2)
                self.assertEqual(state_after["last_backoff_seconds"], 120.0)
                self.assertEqual(
                    completed_issues.parse_datetime(
                        state_after["cooldown_until"]
                    ),
                    retry_time
                    + completed_issues.timedelta(seconds=120),
                )

    def test_run_once_honors_retry_after_header_cooldown(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        error = completed_issues.GitHubIssueSearchError(
            "GitHub issue search returned HTTP 403: secondary rate limit",
            status_code=403,
            retry_after_seconds=120.0,
            rate_limited=True,
            retryable=True,
        )
        env = {
            "GITHUB_ISSUES_SEARCH_SPACING_SECONDS": "0",
            "GITHUB_ISSUES_MIN_REFRESH_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(
            completed_issues, "github_token", return_value="test-token"
        ), mock.patch.object(
            completed_issues,
            "_http_search",
            side_effect=lambda *args, **kwargs: (_ for _ in ()).throw(error),
        ), mock.patch.object(
            completed_issues.random, "uniform", return_value=1.0
        ):
            with self.assertRaises(completed_issues.GitHubIssueSearchError):
                completed_issues.run_once(now=now, state_dir=self.root)
        search_state = completed_issues.load_search_state(self.root)
        self.assertEqual(
            completed_issues.parse_datetime(search_state["cooldown_until"]),
            now + completed_issues.timedelta(seconds=120),
        )

    def test_run_once_reuses_etag_cache_on_304(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        since = now - completed_issues.timedelta(days=30)
        query = completed_issues.build_query("givilamer2", since)
        cache_key = completed_issues._search_cache_key(query, 1)
        cached_payload = {
            "total_count": 1,
            "items": [search_item(42, "2027-01-02T06:00:00Z", title="Cached")],
        }
        completed_issues.save_search_cache(
            self.root,
            {cache_key: {"etag": '"etag-1"', "payload": cached_payload}},
        )
        calls = []

        def fake_http(query_arg, token, page=1, **kwargs):
            calls.append(
                {
                    "page": page,
                    "etag": kwargs.get("etag"),
                }
            )
            return None, {
                "status_code": 304,
                "ok": True,
                "etag": '"etag-1"',
                "not_modified": True,
            }

        env = {
            "GITHUB_ISSUES_SEARCH_SPACING_SECONDS": "0",
            "GITHUB_ISSUES_MIN_REFRESH_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(
            completed_issues, "github_token", return_value="test-token"
        ), mock.patch.object(
            completed_issues, "_http_search", side_effect=fake_http
        ):
            state = completed_issues.run_once(
                now=now, state_dir=self.root
            )
        self.assertEqual(calls, [{"page": 1, "etag": '"etag-1"'}])
        self.assertEqual([issue["number"] for issue in state["issues"]], [42])
        self.assertEqual(state["issues"][0]["title"], "Cached")
        search_state = completed_issues.load_search_state(self.root)
        self.assertEqual(search_state["consecutive_failures"], 0)
        self.assertIsNone(search_state["cooldown_until"])

    def test_run_once_spaces_pages_and_skips_recent_cached_refresh(self):
        now = datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc)
        first_page = [
            search_item(index, "2027-01-02T06:00:00Z")
            for index in range(1, 101)
        ]
        second_page = [
            search_item(101, "2027-01-02T06:30:00Z", title="Second page")
        ]
        pages = []

        def fake_http(query, token, page=1, **kwargs):
            pages.append(page)
            payload = {
                "total_count": 101,
                "items": first_page if page == 1 else second_page,
            }
            return payload, {
                "status_code": 200,
                "ok": True,
                "etag": f'"etag-{page}"',
                "not_modified": False,
            }

        env = {
            "GITHUB_ISSUES_SEARCH_SPACING_SECONDS": "1.5",
            "GITHUB_ISSUES_MIN_REFRESH_SECONDS": "0",
        }
        slept = []
        with mock.patch.dict(os.environ, env), mock.patch.object(
            completed_issues, "github_token", return_value="test-token"
        ), mock.patch.object(
            completed_issues, "_http_search", side_effect=fake_http
        ):
            state = completed_issues.run_once(
                now=now,
                state_dir=self.root,
                sleep_fn=slept.append,
            )
        self.assertEqual(pages, [1, 2])
        self.assertEqual(slept, [1.5])
        self.assertEqual(len(state["issues"]), 101)

        # A recent cached result prevents an immediate restart burst.
        pages.clear()
        env["GITHUB_ISSUES_SEARCH_SPACING_SECONDS"] = "0"
        env["GITHUB_ISSUES_MIN_REFRESH_SECONDS"] = "1800"
        with mock.patch.dict(os.environ, env), mock.patch.object(
            completed_issues, "github_token", return_value="test-token"
        ), mock.patch.object(
            completed_issues, "_http_search", side_effect=fake_http
        ):
            cached_result = completed_issues.run_once(
                now=now + completed_issues.timedelta(minutes=5),
                state_dir=self.root,
            )
            self.assertEqual(pages, [])
            self.assertEqual(cached_result["checked_at"], state["checked_at"])
            completed_issues.run_once(
                now=now + completed_issues.timedelta(minutes=5),
                state_dir=self.root,
                force=True,
            )
            self.assertEqual(pages, [1, 2])


if __name__ == "__main__":
    unittest.main()
