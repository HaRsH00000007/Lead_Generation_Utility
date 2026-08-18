"""PHASE 5 - batched per-domain crawling.

``crawl_domain`` now takes a round of URLs off the priority queue instead of
one, so the fetcher can group any browser rendering into a single dispatched
pass. Everything else about the crawl is unchanged, and the tests below pin
that down:

* ``batch_size=1`` must reproduce the sequential crawl exactly.
* Results are processed in the priority order they were popped.
* Links found in one round compete for priority in the next.
* The per-domain page limit still holds when a page discovers 100 links.
* One failure inside a batch does not take the rest of the batch with it.
* Policy - robots, SSRF - still runs per URL, so batching cannot widen what we
  are allowed to fetch.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from app.config import Settings
from app.constants import DomainStatus, FetchStatus
from app.crawler.base import PageResult, PageStatus
from app.crawler.config import CrawlConfig, CrawlEngine
from app.scraper.crawler import crawl_domain, seed_queue_for_domain
from app.scraper.fetcher import Fetcher

from test_phase4_crawler_engine import FakeBrowser, auto_config

DOMAIN = "firm-demo.com"
BASE = f"https://{DOMAIN}"


def page(title: str, body: str = "", links: str = "") -> str:
    return (
        f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
        f"<p>{body or 'A New York law firm serving clients since 1990. '* 3}</p>"
        f"{links}</body></html>"
    )


TEAM = page(
    "Our team",
    "Meet the attorneys of the firm.",
    "".join(f'<a href="/team/person-{i}">Person {i}</a>' for i in range(1, 6)),
)
CONTACT = page("Contact us", "Email <a href='mailto:info@firm-demo.com'>info@firm-demo.com</a>.")
PERSON = page("Jane Doe", "Partner. <a href='mailto:jane.doe@firm-demo.com'>jane.doe@firm-demo.com</a>")


def mock_site(**overrides: str) -> None:
    """Every path on the demo firm answers, unless overridden."""
    for path, html in overrides.items():
        respx.get(f"{BASE}{path}").mock(return_value=httpx.Response(200, html=html))
    respx.get(url__startswith=f"{BASE}/team/").mock(
        return_value=httpx.Response(200, html=PERSON))
    respx.get(url__startswith=BASE).mock(
        return_value=httpx.Response(200, html=page("Home", links='<a href="/team">Team</a>')))


def settings_with(**overrides) -> Settings:
    from app.config import Settings as S

    base = dict(
        respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
        retry_backoff_seconds=0.0, request_timeout=5.0, crawl_concurrency=4,
        per_host_concurrency=2, max_pages_per_domain=6, allow_private_networks=False,
    )
    base.update(overrides)
    return S(**base)


# ---------------------------------------------------------------------------
# batch_size=1 must be the original crawl
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestSequentialEquivalence:
    @respx.mock
    async def test_batch_of_one_matches_the_sequential_crawl(self, settings_for_tests):
        mock_site(**{"/team": TEAM, "/contact": CONTACT})

        async def run(batch_size):
            async with Fetcher(settings_for_tests,
                               crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                        batch_size=batch_size)) as fetcher:
                return await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                          max_pages=6, batch_size=batch_size)

        one = await run(1)
        four = await run(4)

        assert one.pages_fetched == four.pages_fetched
        assert one.status is four.status
        # Same pages, and the same contacts out of them.
        assert {u.rstrip("/") for u in one.crawled_urls} == {u.rstrip("/") for u in four.crawled_urls}
        assert ({h.email for e in one.extractions for h in e.emails}
                == {h.email for e in four.extractions for h in e.emails})

    @respx.mock
    async def test_results_are_processed_in_priority_order(self, settings_for_tests):
        mock_site(**{"/team": TEAM, "/contact": CONTACT})
        seen: list[str] = []

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=5)) as fetcher:
            await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                               max_pages=5, batch_size=5,
                               on_page=lambda url, _e: seen.append(url))

        # The homepage seeds at priority 90 and must be handled first even
        # though the whole round was fetched concurrently.
        assert seen, "on_page should have fired"
        assert seen[0].rstrip("/") == BASE
        # /contact outranks /about in guess_priority_paths, so it comes first.
        order = [u for u in seen if "/contact" in u or "/about" in u]
        if len(order) >= 2:
            assert "/contact" in order[0]


# ---------------------------------------------------------------------------
# Batching mechanics
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestBatching:
    @respx.mock
    async def test_a_round_is_fetched_together(self, settings_for_tests):
        """Four URLs per round means four rounds for twelve pages, not twelve."""
        mock_site(**{"/team": TEAM, "/contact": CONTACT})
        rounds: list[int] = []

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=4)) as fetcher:
            original = fetcher.fetch_batch

            async def counting(urls, **kwargs):
                rounds.append(len(urls))
                return await original(urls, **kwargs)

            fetcher.fetch_batch = counting
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=8, batch_size=4)

        assert result.pages_fetched > 1
        assert rounds, "the batch path should have been used"
        assert max(rounds) <= 4, "a round must never exceed the batch size"

    @respx.mock
    async def test_a_batch_never_exceeds_the_remaining_page_budget(self, settings_for_tests):
        mock_site(**{"/team": TEAM, "/contact": CONTACT})
        sizes: list[int] = []

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=10)) as fetcher:
            original = fetcher.fetch_batch

            async def counting(urls, **kwargs):
                sizes.append(len(urls))
                return await original(urls, **kwargs)

            fetcher.fetch_batch = counting
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=3, batch_size=10)

        assert result.pages_fetched <= 3
        assert all(size <= 3 for size in sizes)

    @respx.mock
    async def test_the_global_page_budget_caps_the_round_size(self, settings_for_tests):
        """A round must never be larger than the pages left in the run budget."""
        mock_site(**{"/team": TEAM, "/contact": CONTACT})
        remaining = [2]
        sizes: list[int] = []

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=8)) as fetcher:
            original = fetcher.fetch_batch

            async def counting(urls, **kwargs):
                sizes.append(len(urls))
                return await original(urls, **kwargs)

            fetcher.fetch_batch = counting
            await crawl_domain(
                fetcher, DOMAIN, [], config=settings_for_tests, max_pages=10,
                batch_size=8, budget=lambda: remaining[0],
            )

        assert sizes, "the batch path should have been used"
        assert all(size <= 2 for size in sizes), f"a round exceeded the budget: {sizes}"

    @respx.mock
    async def test_an_exhausted_budget_stops_the_domain(self, settings_for_tests):
        mock_site(**{"/team": TEAM, "/contact": CONTACT})

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=8)) as fetcher:
            result = await crawl_domain(
                fetcher, DOMAIN, [], config=settings_for_tests, max_pages=10,
                batch_size=8, budget=lambda: 0,
            )

        assert result.pages_fetched == 0
        assert result.status is DomainStatus.SKIPPED_BUDGET

    @respx.mock
    async def test_the_domain_page_limit_holds_against_many_discovered_links(
        self, settings_for_tests
    ):
        """Section 9: 100 discovered profiles must not become a 100-page crawl."""
        many = page("Our team", "Attorneys.", "".join(
            f'<a href="/team/person-{i}">Person {i}</a>' for i in range(100)))
        mock_site(**{"/team": many, "/contact": CONTACT})

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=5)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=6, batch_size=5)

        assert result.pages_fetched <= 6


# ---------------------------------------------------------------------------
# Dynamic discovery still feeds the queue
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestDynamicDiscovery:
    @respx.mock
    async def test_profiles_found_on_a_team_page_get_crawled(self, settings_for_tests):
        """Section 7: /team discovers /team/person-N, which must be crawlable."""
        mock_site(**{"/team": TEAM, "/contact": CONTACT})

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=4)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=12, batch_size=4)

        crawled = " ".join(result.crawled_urls)
        assert "/team/person-" in crawled, "discovered profile pages should be crawled"
        emails = {hit.email for e in result.extractions for hit in e.emails}
        assert "jane.doe@firm-demo.com" in emails

    @respx.mock
    async def test_discovery_still_happens_at_batch_size_one(self, settings_for_tests):
        mock_site(**{"/team": TEAM, "/contact": CONTACT})

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=1)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=12, batch_size=1)

        assert "/team/person-" in " ".join(result.crawled_urls)


# ---------------------------------------------------------------------------
# Partial failure (section 12)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestPartialBatchFailure:
    @respx.mock
    async def test_one_bad_url_does_not_kill_the_round(self, settings_for_tests):
        """A -> ok, B -> 404, C -> ok: the batch continues and records B."""
        respx.get(f"{BASE}/contact").mock(return_value=httpx.Response(404))
        respx.get(f"{BASE}/team").mock(return_value=httpx.Response(200, html=TEAM))
        respx.get(url__startswith=f"{BASE}/team/").mock(
            return_value=httpx.Response(200, html=PERSON))
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=page("Home")))

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=5)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=8, batch_size=5)

        assert result.pages_fetched >= 2, "healthy pages in the batch still processed"
        assert result.pages_failed >= 1
        assert "HTTP_404" in result.failures

    @respx.mock
    async def test_a_blocked_page_stops_the_domain(self, settings_for_tests, blocked_html):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=blocked_html))

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=4)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=8, batch_size=4)

        assert result.blocked is True
        assert result.status is DomainStatus.BLOCKED

    @respx.mock
    async def test_repeated_failures_end_the_domain(self, settings_for_tests):
        respx.get(url__startswith=BASE).mock(return_value=httpx.Response(500))

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX,
                                                    batch_size=4)) as fetcher:
            result = await crawl_domain(fetcher, DOMAIN, [], config=settings_for_tests,
                                        max_pages=20, batch_size=4)

        assert result.status is DomainStatus.FAILED
        assert result.pages_fetched == 0
        assert result.pages_failed <= 8, "should give up, not burn the whole budget"


# ---------------------------------------------------------------------------
# fetch_batch itself
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestFetchBatch:
    @respx.mock
    async def test_results_come_back_in_request_order(self, settings_for_tests):
        for index in range(5):
            respx.get(f"{BASE}/p{index}").mock(
                return_value=httpx.Response(200, html=page(f"Page {index}")))

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            urls = [f"{BASE}/p{i}" for i in range(5)]
            results = await fetcher.fetch_batch(urls)

        assert [r.url for r in results] == urls

    @respx.mock
    async def test_an_empty_batch_is_free(self, settings_for_tests):
        async with Fetcher(settings_for_tests) as fetcher:
            assert await fetcher.fetch_batch([]) == []
        assert respx.calls.call_count == 0

    @respx.mock
    async def test_every_result_is_recorded_in_stats(self, settings_for_tests):
        respx.get(f"{BASE}/a").mock(return_value=httpx.Response(200, html=page("A")))
        respx.get(f"{BASE}/b").mock(return_value=httpx.Response(404))

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            await fetcher.fetch_batch([f"{BASE}/a", f"{BASE}/b"])
            stats = fetcher.stats.as_dict()

        assert stats["attempted"] == 2
        assert stats["succeeded"] == 1
        assert stats["failed"] == 1

    @respx.mock
    async def test_results_stream_as_they_land(self, settings_for_tests):
        for index in range(4):
            respx.get(f"{BASE}/p{index}").mock(
                return_value=httpx.Response(200, html=page(f"Page {index}")))
        streamed: list[str] = []

        async with Fetcher(settings_for_tests,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            await fetcher.fetch_batch([f"{BASE}/p{i}" for i in range(4)],
                                      on_result=lambda r: streamed.append(r.url))

        assert len(streamed) == 4


# ---------------------------------------------------------------------------
# Browser batching (section 3's actual purpose)
# ---------------------------------------------------------------------------

class RecordingBrowser(FakeBrowser):
    """Counts how many separate browser round-trips were made."""

    def __init__(self, html: str, **kwargs):
        super().__init__(html=html, **kwargs)
        self.batches: list[list[str]] = []

    async def crawl_many(self, urls, options=None, *, on_result=None, should_stop=None):
        self.batches.append(list(urls))
        return await super().crawl_many(urls, options, on_result=on_result,
                                        should_stop=should_stop)


@pytest.mark.asyncio
class TestBrowserBatching:
    @respx.mock
    async def test_a_whole_round_renders_in_one_browser_pass(
        self, settings_for_tests, js_shell_html
    ):
        """The point of batching: 4 JS pages should be 1 dispatched pass, not 4."""
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=js_shell_html))
        browser = RecordingBrowser(html=page("Rendered", "Real content at last."))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=4)) as fetcher:
            results = await fetcher.fetch_batch([f"{BASE}/p{i}" for i in range(4)])

        assert len(browser.batches) == 1, "one dispatched batch, not four round-trips"
        assert len(browser.batches[0]) == 4
        assert all(r.ok for r in results)

    @respx.mock
    async def test_a_batch_that_needs_no_browser_launches_none(
        self, settings_for_tests, directory_html
    ):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=directory_html))
        browser = RecordingBrowser(html=page("Rendered"))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=4)) as fetcher:
            await fetcher.fetch_batch([f"{BASE}/p{i}" for i in range(4)])

        assert browser.batches == []
        assert fetcher.browser_pages == 0

    @respx.mock
    async def test_only_the_pages_that_need_it_are_rendered(self, settings_for_tests,
                                                            js_shell_html, directory_html):
        respx.get(f"{BASE}/spa").mock(return_value=httpx.Response(200, html=js_shell_html))
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=directory_html))
        browser = RecordingBrowser(html=page("Rendered", "Real content."))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=4)) as fetcher:
            await fetcher.fetch_batch([f"{BASE}/ok1", f"{BASE}/spa", f"{BASE}/ok2"])

        assert len(browser.batches) == 1
        assert browser.batches[0] == [f"{BASE}/spa"], "only the JS page needs a browser"

    @respx.mock
    async def test_the_browser_budget_caps_a_batch(self, settings_for_tests, js_shell_html):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=js_shell_html))
        browser = RecordingBrowser(html=page("Rendered", "Real content."))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=6,
                                                    max_browser_pages_per_run=2)) as fetcher:
            await fetcher.fetch_batch([f"{BASE}/p{i}" for i in range(6)])

        assert sum(len(b) for b in browser.batches) == 2

    @respx.mock
    async def test_an_empty_render_never_replaces_a_better_http_result(
        self, settings_for_tests, js_shell_html
    ):
        """Section 14: the empty browser result must lose to real HTTP content."""
        rich = page("Contact", "Reach us at info@firm-demo.com in New York. " * 5)
        respx.get(f"{BASE}/rich").mock(return_value=httpx.Response(200, html=rich))
        respx.get(f"{BASE}/spa").mock(return_value=httpx.Response(200, html=js_shell_html))
        browser = RecordingBrowser(html="<html><body></body></html>")

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=4)) as fetcher:
            results = await fetcher.fetch_batch([f"{BASE}/rich", f"{BASE}/spa"])

        assert "info@firm-demo.com" in results[0].html, "rich HTTP page kept intact"
        assert results[1].status is FetchStatus.JS_REQUIRED, "empty render is not an improvement"

    @respx.mock
    async def test_cross_domain_isolation(self, settings_for_tests, js_shell_html):
        """A batch is always one domain, so no session state can leak between firms."""
        respx.get(url__startswith="https://firm-a-demo.com").mock(
            return_value=httpx.Response(200, html=js_shell_html))
        respx.get(url__startswith="https://firm-b-demo.com").mock(
            return_value=httpx.Response(200, html=js_shell_html))
        browser = RecordingBrowser(html=page("Rendered", "Real content."))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(batch_size=4)) as fetcher:
            await crawl_domain(fetcher, "firm-a-demo.com", [],
                               config=settings_for_tests, max_pages=3, batch_size=4)
            await crawl_domain(fetcher, "firm-b-demo.com", [],
                               config=settings_for_tests, max_pages=3, batch_size=4)

        for batch in browser.batches:
            domains = {u.split("/")[2] for u in batch}
            assert len(domains) == 1, f"a batch mixed domains: {domains}"


# ---------------------------------------------------------------------------
# Policy, under batching (section 11)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestPolicyUnderBatching:
    @respx.mock
    async def test_a_private_address_in_a_batch_never_reaches_the_browser(
        self, settings_for_tests
    ):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=page("Home")))
        browser = RecordingBrowser(html=page("Rendered"))

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.CRAWL4AI,
                                                    batch_size=4)) as fetcher:
            results = await fetcher.fetch_batch([
                "http://127.0.0.1:8000/admin",
                "http://192.168.0.1/",
            ])

        assert all(r.status is FetchStatus.SSRF_BLOCKED for r in results)
        assert browser.batches == [], "the SSRF guard runs before any engine"

    @respx.mock
    async def test_a_robots_disallowed_url_in_a_batch_never_reaches_the_browser(self):
        respx.get("https://polite-demo.org/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private"))
        respx.get(url__startswith="https://polite-demo.org/public").mock(
            return_value=httpx.Response(200, html=page("Public")))
        browser = RecordingBrowser(html=page("Rendered"))

        async with Fetcher(settings_with(respect_robots=True), browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.CRAWL4AI,
                                                    batch_size=4)) as fetcher:
            results = await fetcher.fetch_batch([
                "https://polite-demo.org/private/people",
                "https://polite-demo.org/private/team",
            ])

        assert all(r.status is FetchStatus.ROBOTS_BLOCKED for r in results)
        assert browser.batches == [], "robots is enforced before the browser"

    @respx.mock
    async def test_a_mixed_batch_blocks_only_what_policy_forbids(self):
        respx.get("https://polite-demo.org/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private"))
        respx.get(url__startswith="https://polite-demo.org/public").mock(
            return_value=httpx.Response(200, html=page("Public", "Contact info@polite-demo.org")))

        async with Fetcher(settings_with(respect_robots=True),
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            results = await fetcher.fetch_batch([
                "https://polite-demo.org/public/contact",
                "https://polite-demo.org/private/people",
            ])

        assert results[0].ok is True
        assert results[1].status is FetchStatus.ROBOTS_BLOCKED


# ---------------------------------------------------------------------------
# Retries (section 13)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestRetriesInBatches:
    @respx.mock
    async def test_a_transient_failure_is_retried(self):
        calls = {"n": 0}

        def flaky(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, html=page("Recovered"))

        respx.get(f"{BASE}/flaky").mock(side_effect=flaky)

        async with Fetcher(settings_with(max_retries=2, retry_backoff_seconds=0.0),
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            results = await fetcher.fetch_batch([f"{BASE}/flaky"])

        assert results[0].ok is True
        assert calls["n"] == 2

    @respx.mock
    async def test_a_403_is_not_retried(self):
        route = respx.get(f"{BASE}/forbidden").mock(return_value=httpx.Response(403))

        async with Fetcher(settings_with(max_retries=2, retry_backoff_seconds=0.0),
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            results = await fetcher.fetch_batch([f"{BASE}/forbidden"])

        assert results[0].status is FetchStatus.HTTP_403
        assert route.call_count == 1, "a 403 is a decision, not a transient failure"
