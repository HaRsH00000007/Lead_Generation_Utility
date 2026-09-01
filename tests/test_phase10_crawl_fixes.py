"""PHASE 10 - crawl-throughput fixes.

Regression tests for the audited defects:

* DNS for the SSRF guard resolves through the event loop, with a per-host TTL
  cache that stores real IP lists (never a pass/fail verdict).
* Timeouts get their own, smaller retry allowance; the connect phase gets its
  own, shorter timeout.
* robots.txt is cached per host, not per scheme+host.
* A host-politeness delay never holds the run-wide concurrency slot.
* Visible text is stripped once per fetched body and reused.
* Domain parallelism is capped by max_parallel_domains.
* The global page budget is a reservation, so concurrent domains cannot
  overshoot max_total_pages.
* Registrable domains come from the Public Suffix List, with the curated
  fallback intact.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
import respx

from app.constants import DomainStatus, FetchStatus
from app.scraper import fetcher as fetcher_module
from app.scraper import validators
from app.scraper.crawler import DomainCrawlResult
from app.scraper.fetcher import Fetcher, FetchResult
from app.scraper.validators import (
    DNS_FAILURE_TTL_SECONDS,
    UrlValidationError,
    clear_dns_cache,
    registrable_domain,
    resolve_host_async,
    validate_url_async,
)
from app.services.crawl_service import DomainTarget, crawl_domains

BASE = "https://acmelaw-test.com"


@pytest.fixture(autouse=True)
def _clean_dns_cache():
    clear_dns_cache()
    yield
    clear_dns_cache()


@pytest.fixture
def robots_allow_all():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{BASE}/robots.txt").mock(return_value=httpx.Response(404))
        yield mock


def _addrinfo(ip: str):
    import socket

    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


# ---------------------------------------------------------------------------
# async DNS resolution + cache
# ---------------------------------------------------------------------------

class TestAsyncDnsResolution:
    async def test_hostname_resolving_private_is_rejected(self, monkeypatch):
        """The SSRF guard checks the same resolved IPs on the async path."""
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", lambda *a, **k: _fake(_addrinfo("127.0.0.1")))
        with pytest.raises(UrlValidationError):
            await validate_url_async("https://evil-rebind.com/", resolve_dns=True)

    async def test_public_resolution_is_accepted(self, monkeypatch):
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", lambda *a, **k: _fake(_addrinfo("93.184.216.34")))
        result = await validate_url_async("https://fine-host.com/x", resolve_dns=True)
        assert result.host == "fine-host.com"

    async def test_resolved_ips_are_cached_within_ttl(self, monkeypatch):
        calls = {"n": 0}

        async def fake(*a, **k):
            calls["n"] += 1
            return _addrinfo("93.184.216.34")

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", fake)
        first = await resolve_host_async("cache-demo.com", cache_ttl=300.0)
        second = await resolve_host_async("cache-demo.com", cache_ttl=300.0)
        assert calls["n"] == 1
        # The cache stores the real IP list, so a cached hit still hands the
        # SSRF check actual addresses to inspect.
        assert first == second and str(first[0]) == "93.184.216.34"

    async def test_ttl_zero_disables_the_cache(self, monkeypatch):
        calls = {"n": 0}

        async def fake(*a, **k):
            calls["n"] += 1
            return _addrinfo("93.184.216.34")

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", fake)
        await resolve_host_async("nocache-demo.com", cache_ttl=0.0)
        await resolve_host_async("nocache-demo.com", cache_ttl=0.0)
        assert calls["n"] == 2

    async def test_failed_lookups_are_cached_only_briefly(self, monkeypatch):
        async def fail(*a, **k):
            raise OSError("resolver down")

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", fail)
        assert await resolve_host_async("down-demo.com", cache_ttl=300.0) == []
        expires_at, ips = validators._dns_cache["down-demo.com"]
        assert ips == []
        assert expires_at - time.monotonic() <= DNS_FAILURE_TTL_SECONDS + 0.1

    async def test_fetcher_blocks_a_host_that_resolves_private(
        self, settings_for_tests, monkeypatch
    ):
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", lambda *a, **k: _fake(_addrinfo("10.0.0.5")))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch("https://rebound-demo.com/page")
        assert result.status is FetchStatus.SSRF_BLOCKED


async def _fake(value):
    return value


# ---------------------------------------------------------------------------
# retry ladder + connect timeout
# ---------------------------------------------------------------------------

class TestTimeoutRetryLadder:
    async def test_timeouts_use_the_smaller_allowance(self, settings_for_tests, robots_allow_all):
        settings_for_tests.max_retries = 3
        settings_for_tests.max_timeout_retries = 1
        settings_for_tests.retry_backoff_seconds = 0
        route = robots_allow_all.get(f"{BASE}/slow").mock(
            side_effect=httpx.ReadTimeout("too slow")
        )
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/slow")
        assert result.status is FetchStatus.TIMEOUT
        assert route.call_count == 2, "a timeout gets max_timeout_retries retries, not max_retries"

    async def test_other_transient_failures_keep_full_retries(
        self, settings_for_tests, robots_allow_all
    ):
        settings_for_tests.max_retries = 3
        settings_for_tests.max_timeout_retries = 1
        settings_for_tests.retry_backoff_seconds = 0
        route = robots_allow_all.get(f"{BASE}/flaky").mock(return_value=httpx.Response(503))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/flaky")
        assert result.status is FetchStatus.HTTP_5XX
        assert route.call_count == 4

    async def test_connect_timeout_is_configured_separately(self, settings_for_tests):
        settings_for_tests.connect_timeout = 3.5
        settings_for_tests.request_timeout = 11.0
        async with Fetcher(settings_for_tests) as fetcher:
            timeout = fetcher._client.timeout
        assert timeout.connect == 3.5
        assert timeout.read == 11.0


# ---------------------------------------------------------------------------
# robots cache keyed per host
# ---------------------------------------------------------------------------

class TestRobotsCacheKey:
    async def test_robots_is_fetched_once_across_schemes(self, settings_for_tests):
        settings_for_tests.respect_robots = True
        with respx.mock(assert_all_called=False) as mock:
            http_robots = mock.get("http://scheme-demo.com/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            https_robots = mock.get("https://scheme-demo.com/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            body = "<html><body><h1>Hi</h1><p>%s</p></body></html>" % (
                "Contact hello@scheme-demo.com for details about the firm. " * 2
            )
            mock.get("http://scheme-demo.com/a").mock(return_value=httpx.Response(200, html=body))
            mock.get("https://scheme-demo.com/b").mock(return_value=httpx.Response(200, html=body))
            async with Fetcher(settings_for_tests) as fetcher:
                await fetcher.fetch("http://scheme-demo.com/a")
                await fetcher.fetch("https://scheme-demo.com/b")
        assert http_robots.call_count + https_robots.call_count == 1

    async def test_disallow_still_applies_across_schemes(self, settings_for_tests):
        settings_for_tests.respect_robots = True
        with respx.mock(assert_all_called=False) as mock:
            mock.get("http://scheme-demo.com/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            mock.get("https://scheme-demo.com/robots.txt").mock(
                return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
            )
            page = mock.get("https://scheme-demo.com/private/x").mock(
                return_value=httpx.Response(200, html="<html>x</html>")
            )
            mock.get("http://scheme-demo.com/ok").mock(
                return_value=httpx.Response(200, html="<html><body><h1>Hi</h1><p>Real page content with enough words to classify as OK.</p></body></html>")
            )
            async with Fetcher(settings_for_tests) as fetcher:
                await fetcher.fetch("http://scheme-demo.com/ok")
                result = await fetcher.fetch("https://scheme-demo.com/private/x")
        assert result.status is FetchStatus.ROBOTS_BLOCKED
        assert not page.called


# ---------------------------------------------------------------------------
# host delay must not park the global slot
# ---------------------------------------------------------------------------

class TestHostDelayHoldsOnlyTheHostSlot:
    async def test_another_host_proceeds_during_a_host_delay(self, settings_for_tests):
        """With one global slot, host A's politeness sleep must not stall host B."""
        # A 1.0s delay with 0.5s thresholds leaves half a second of slack on
        # either side, so the assertion holds even under heavy CPU contention.
        settings_for_tests.per_host_delay_seconds = 1.0
        settings_for_tests.crawl_concurrency = 1
        body = "<html><body><h1>Hi</h1><p>%s</p></body></html>" % (
            "A page with enough visible text to count as real content here. " * 2
        )
        done_at: dict[str, float] = {}
        statuses: dict[str, str] = {}
        with respx.mock(assert_all_called=False) as mock:
            for url in ("https://host-a.com/1", "https://host-a.com/2", "https://host-b.com/1"):
                mock.get(url).mock(return_value=httpx.Response(200, html=body))

            async def timed(fetcher: Fetcher, url: str) -> None:
                result = await fetcher.fetch(url)
                done_at[url] = time.monotonic()
                statuses[url] = result.status.value

            start = time.monotonic()
            async with Fetcher(settings_for_tests) as fetcher:
                await asyncio.gather(
                    timed(fetcher, "https://host-a.com/1"),
                    timed(fetcher, "https://host-a.com/2"),
                    timed(fetcher, "https://host-b.com/1"),
                )
        assert all(s == "OK" for s in statuses.values()), statuses
        # One of host-a's two requests waits out the politeness delay (which
        # one is a race on DNS resolution); host-b.com/1 must not wait at all.
        host_a = sorted(
            done_at[u] - start for u in ("https://host-a.com/1", "https://host-a.com/2")
        )
        assert done_at["https://host-b.com/1"] - start < 0.5, (done_at, start)
        assert host_a[0] < 0.5 and host_a[1] >= 0.5, (done_at, start)


# ---------------------------------------------------------------------------
# visible text computed once per body
# ---------------------------------------------------------------------------

class TestRoughTextComputedOnce:
    async def test_one_strip_per_fetched_body(
        self, settings_for_tests, robots_allow_all, monkeypatch
    ):
        calls = {"n": 0}
        original = fetcher_module._rough_text

        def counting(html: str) -> str:
            calls["n"] += 1
            return original(html)

        monkeypatch.setattr(fetcher_module, "_rough_text", counting)
        body = "<html><body><h1>Team</h1><p>%s</p></body></html>" % (
            "Meet the partners of the firm and email hello@acmelaw-test.com today. " * 3
        )
        robots_allow_all.get(f"{BASE}/team").mock(return_value=httpx.Response(200, html=body))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await fetcher.fetch(f"{BASE}/team")
        assert result.ok
        assert calls["n"] == 1, "classification and escalation checks must share one strip"

    def test_visible_text_len_is_cached_on_the_result(self, monkeypatch):
        calls = {"n": 0}
        original = fetcher_module._rough_text

        def counting(html: str) -> str:
            calls["n"] += 1
            return original(html)

        monkeypatch.setattr(fetcher_module, "_rough_text", counting)
        result = FetchResult(
            url="https://x.com", final_url="https://x.com",
            status=FetchStatus.OK, html="<p>hello there</p>",
        )
        first = result.visible_text_len()
        second = result.visible_text_len()
        assert first == second == len("hello there")
        assert calls["n"] == 1


# ---------------------------------------------------------------------------
# domain parallelism + page-budget reservation
# ---------------------------------------------------------------------------

def _targets(count: int) -> list[DomainTarget]:
    return [DomainTarget(domain=f"firm-{i}.com") for i in range(count)]


class TestDomainParallelismCap:
    async def test_parallelism_follows_max_parallel_domains(self, settings_for_tests, monkeypatch):
        settings_for_tests.crawl_concurrency = 48
        settings_for_tests.max_parallel_domains = 3
        running = {"now": 0, "peak": 0}

        async def fake_crawl_domain(fetcher, domain, seeds, **kwargs):
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
            await asyncio.sleep(0.01)
            running["now"] -= 1
            return DomainCrawlResult(domain=domain, pages_fetched=1)

        monkeypatch.setattr("app.services.crawl_service.crawl_domain", fake_crawl_domain)
        await crawl_domains(None, _targets(10), settings_for_tests)
        assert running["peak"] == 3


class TestPageBudgetReservation:
    async def test_concurrent_domains_cannot_overshoot_the_budget(
        self, settings_for_tests, monkeypatch
    ):
        """Every parallel domain reading the same counter was the overshoot."""
        settings_for_tests.max_parallel_domains = 8

        async def fake_crawl_domain(fetcher, domain, seeds, *, max_pages=None, **kwargs):
            await asyncio.sleep(0.02)          # all reservations happen while all run
            return DomainCrawlResult(domain=domain, pages_fetched=max_pages)

        monkeypatch.setattr("app.services.crawl_service.crawl_domain", fake_crawl_domain)
        results = await crawl_domains(
            None, _targets(8), settings_for_tests,
            max_pages_per_domain=4, total_page_budget=10,
        )
        total = sum(r.pages_fetched for r in results)
        assert total <= 10, f"crawled {total} pages against a budget of 10"

    async def test_unused_reservation_returns_to_the_pool(self, settings_for_tests, monkeypatch):
        settings_for_tests.max_parallel_domains = 1   # deterministic ordering

        async def fake_crawl_domain(fetcher, domain, seeds, *, max_pages=None, **kwargs):
            return DomainCrawlResult(domain=domain, pages_fetched=1)

        monkeypatch.setattr("app.services.crawl_service.crawl_domain", fake_crawl_domain)
        results = await crawl_domains(
            None, _targets(8), settings_for_tests,
            max_pages_per_domain=4, total_page_budget=10,
        )
        # Each domain reserves 4 but uses 1; without the refund the pool would
        # run dry after three domains.
        assert all(r.status is not DomainStatus.SKIPPED_BUDGET for r in results)
        assert sum(r.pages_fetched for r in results) == 8

    async def test_exhausted_budget_skips_remaining_domains(self, settings_for_tests, monkeypatch):
        settings_for_tests.max_parallel_domains = 1

        async def fake_crawl_domain(fetcher, domain, seeds, *, max_pages=None, **kwargs):
            return DomainCrawlResult(domain=domain, pages_fetched=max_pages)

        monkeypatch.setattr("app.services.crawl_service.crawl_domain", fake_crawl_domain)
        results = await crawl_domains(
            None, _targets(5), settings_for_tests,
            max_pages_per_domain=4, total_page_budget=10,
        )
        skipped = [r for r in results if r.status is DomainStatus.SKIPPED_BUDGET]
        assert sum(r.pages_fetched for r in results) == 10
        assert len(skipped) == 2


# ---------------------------------------------------------------------------
# PSL-backed registrable domains
# ---------------------------------------------------------------------------

class TestPublicSuffixList:
    @pytest.mark.parametrize(
        "value,expected",
        [
            # Suffixes the curated list never knew about.
            ("https://firm.gov.scot/contact", "firm.gov.scot"),
            ("https://www.company.co.zw", "company.co.zw"),
            # ...and the ones it did, unchanged.
            ("https://www.example.co.uk/team", "example.co.uk"),
            ("https://sub.example.com.au/x", "example.com.au"),
            ("https://blog.example.com/contact", "example.com"),
        ],
    )
    def test_psl_suffixes_are_recognised(self, value, expected):
        assert registrable_domain(value) == expected

    def test_unknown_tld_keeps_the_company_label(self):
        # get_sld collapses unlisted TLDs; the curated fallback must catch it.
        assert registrable_domain("foo.bar.unknowntld") == "bar.unknowntld"

    def test_shared_hosting_still_keeps_the_company_label(self):
        assert registrable_domain("https://acmelaw.wixsite.com/home") == "acmelaw.wixsite.com"

    def test_curated_fallback_when_psl_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(validators, "_psl_get_sld", None)
        assert registrable_domain("https://www.example.co.uk/team") == "example.co.uk"
        assert registrable_domain("https://blog.example.com/x") == "example.com"
