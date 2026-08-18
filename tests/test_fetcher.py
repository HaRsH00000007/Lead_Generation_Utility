"""Fetcher behaviour: robots, failure classification, limits, safety."""

from __future__ import annotations

import httpx
import pytest
import respx

from app.constants import FetchStatus
from app.scraper.fetcher import Fetcher, classify_body

BASE = "https://acmelaw-test.com"


@pytest.fixture
def robots_allow_all():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{BASE}/robots.txt").mock(return_value=httpx.Response(404))
        yield mock


class TestFailureClassification:
    @pytest.mark.parametrize(
        "code,expected",
        [
            (403, FetchStatus.HTTP_403),
            (404, FetchStatus.HTTP_404),
            (429, FetchStatus.HTTP_429),
            (500, FetchStatus.HTTP_5XX),
            (503, FetchStatus.HTTP_5XX),
            (418, FetchStatus.HTTP_4XX),
        ],
    )
    async def test_http_errors(self, settings_for_tests, robots_allow_all, code, expected):
        robots_allow_all.get(f"{BASE}/page").mock(return_value=httpx.Response(code))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/page")
        assert result.status is expected
        assert not result.ok

    async def test_timeout(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/slow").mock(side_effect=httpx.ReadTimeout("too slow"))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/slow")
        assert result.status is FetchStatus.TIMEOUT

    async def test_dns_error(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/x").mock(
            side_effect=httpx.ConnectError("[Errno -2] Name or service not known")
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/x")
        assert result.status is FetchStatus.DNS_ERROR

    async def test_tls_error(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/x").mock(
            side_effect=httpx.ConnectError("certificate verify failed: self signed certificate")
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/x")
        assert result.status is FetchStatus.TLS_ERROR

    async def test_non_html_is_rejected(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/file").mock(
            return_value=httpx.Response(200, content=b"%PDF-1.4", headers={"content-type": "application/pdf"})
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/file")
        assert result.status is FetchStatus.NON_HTML

    async def test_oversized_response_rejected(self, settings_for_tests, robots_allow_all):
        settings_for_tests.max_response_size = 500
        body = b"<html><body>" + b"x" * 5000 + b"</body></html>"
        robots_allow_all.get(f"{BASE}/big").mock(
            return_value=httpx.Response(200, content=body, headers={"content-type": "text/html"})
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/big")
        assert result.status is FetchStatus.CONTENT_TOO_LARGE

    async def test_one_failure_does_not_stop_other_urls(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/bad").mock(return_value=httpx.Response(500))
        robots_allow_all.get(f"{BASE}/good").mock(
            return_value=httpx.Response(
                200,
                html="<html><body><h1>Contact</h1><p>Reach us at hello@acmelaw-test.com any weekday.</p></body></html>",
            )
        )
        async with Fetcher(settings_for_tests) as fetcher:
            results = await fetcher.fetch_many([f"{BASE}/bad", f"{BASE}/good"])
        assert results[0].status is FetchStatus.HTTP_5XX
        assert results[1].ok


class TestSafety:
    async def test_private_address_refused_before_any_request(self, settings_for_tests):
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch("http://127.0.0.1:8000/admin")
        assert result.status is FetchStatus.SSRF_BLOCKED

    async def test_non_http_scheme_refused(self, settings_for_tests):
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch("file:///etc/passwd")
        assert result.status is FetchStatus.SSRF_BLOCKED


class TestRobots:
    async def test_disallowed_path_is_not_fetched(self, settings_for_tests):
        settings_for_tests.respect_robots = True
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{BASE}/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            page = mock.get(f"{BASE}/private/data").mock(return_value=httpx.Response(200, html="<html>x</html>"))
            async with Fetcher(settings_for_tests) as fetcher:
                result = await fetcher.fetch(f"{BASE}/private/data")
        assert result.status is FetchStatus.ROBOTS_BLOCKED
        assert not page.called, "a disallowed URL must never be requested"

    async def test_allowed_path_is_fetched(self, settings_for_tests):
        settings_for_tests.respect_robots = True
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{BASE}/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            mock.get(f"{BASE}/contact").mock(
                return_value=httpx.Response(
                    200,
                    html="<html><body><h1>Contact Us</h1><p>Email hello@acmelaw-test.com to reach the team today.</p></body></html>",
                )
            )
            async with Fetcher(settings_for_tests) as fetcher:
                result = await fetcher.fetch(f"{BASE}/contact")
        assert result.ok

    async def test_missing_robots_fails_open(self, settings_for_tests):
        settings_for_tests.respect_robots = True
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{BASE}/robots.txt").mock(return_value=httpx.Response(404))
            mock.get(f"{BASE}/team").mock(
                return_value=httpx.Response(
                    200,
                    html="<html><body><h1>Team</h1><p>Contact john@acmelaw-test.com for enquiries about our services.</p></body></html>",
                )
            )
            async with Fetcher(settings_for_tests) as fetcher:
                result = await fetcher.fetch(f"{BASE}/team")
        assert result.ok


class TestRetries:
    async def test_transient_errors_are_retried(self, settings_for_tests, robots_allow_all):
        settings_for_tests.max_retries = 2
        settings_for_tests.retry_backoff_seconds = 0
        route = robots_allow_all.get(f"{BASE}/flaky").mock(
            side_effect=[
                httpx.Response(503),
                httpx.Response(503),
                httpx.Response(200, html="<html><body><h1>Hi</h1><p>Reach hello@acmelaw-test.com for details on our team.</p></body></html>"),
            ]
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/flaky")
        assert result.ok
        assert route.call_count == 3

    async def test_permanent_errors_are_not_retried(self, settings_for_tests, robots_allow_all):
        settings_for_tests.max_retries = 3
        settings_for_tests.retry_backoff_seconds = 0
        route = robots_allow_all.get(f"{BASE}/gone").mock(return_value=httpx.Response(404))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/gone")
        assert result.status is FetchStatus.HTTP_404
        assert route.call_count == 1


class TestBodyClassification:
    def test_detects_anti_bot_interstitial(self, blocked_html):
        assert classify_body(blocked_html) is FetchStatus.BLOCKED

    def test_detects_js_only_shell(self, js_shell_html):
        assert classify_body(js_shell_html) is FetchStatus.JS_REQUIRED

    def test_real_content_is_ok(self, team_html):
        assert classify_body(team_html) is FetchStatus.OK

    async def test_blocked_page_is_reported_not_swallowed(self, settings_for_tests, robots_allow_all, blocked_html):
        robots_allow_all.get(f"{BASE}/search").mock(return_value=httpx.Response(200, html=blocked_html))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/search")
        assert result.status is FetchStatus.BLOCKED
        assert not result.ok


class TestStats:
    async def test_stats_are_tracked(self, settings_for_tests, robots_allow_all):
        robots_allow_all.get(f"{BASE}/a").mock(
            return_value=httpx.Response(200, html="<html><body><h1>A</h1><p>Contact us at a@acmelaw-test.com for more information now.</p></body></html>")
        )
        robots_allow_all.get(f"{BASE}/b").mock(return_value=httpx.Response(404))
        async with Fetcher(settings_for_tests) as fetcher:
            await fetcher.fetch_many([f"{BASE}/a", f"{BASE}/b"])
            stats = fetcher.stats.as_dict()
        assert stats["attempted"] == 2
        assert stats["succeeded"] == 1
        assert stats["failed"] == 1
        assert stats["by_status"]["HTTP_404"] == 1
