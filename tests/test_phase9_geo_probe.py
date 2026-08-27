"""PHASE 9 - the cheap geo-discovery pass, before the expensive deep crawl.

Measured failure this addresses: 737 companies discovered, 97 deep crawled, 203
leads, **5 in area** (2.5%). Geographic ranking could not help because nothing
had a geography yet - the directories publish no company address, and The
Manifest's profile pages carry only The Manifest's own Washington DC office. So
every candidate arrived at the crawl as UNKNOWN and the budget went on companies
that could never qualify.

The probe reads each company's location off its *own* site first, over HTTP,
then the deep crawl is gated on the answer.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
import respx

from app.crawler.config import BrowserLane, CrawlConfig, CrawlEngine
from app.discovery.geo_probe import (
    PROBE_PATHS,
    GeoProbe,
    GeoProbeStats,
    apply_probe,
    deep_crawl_allowed,
)
from app.discovery.geography import GeoConfidence, GeoTier
from app.discovery.models import BusinessCandidate, StructuredIntent
from app.scraper.fetcher import Fetcher

DOMAIN = "firm-demo.com"
BASE = f"https://{DOMAIN}"


def nyc() -> StructuredIntent:
    return StructuredIntent(raw_query="accounting firms in New York City",
                            industry="accounting", city="new york city",
                            state="", country="US")


def page(body: str, title: str = "A firm") -> str:
    return (f"<html><head><title>{title}</title></head><body>"
            f"<h1>{title}</h1><p>An accounting practice serving clients since 1998. "
            f"We provide audit, tax and advisory services to growing businesses.</p>"
            f"{body}</body></html>")


def addressed(address: str) -> str:
    return page(f"<footer><address>{address}</address>"
                f"<p>Call us on (212) 555-0100.</p></footer>")


NO_ADDRESS = page("<footer><p>All rights reserved.</p></footer>")

#: A client-rendered shell: real markup, no readable content.
JS_SHELL = ("<html><head><title>Firm</title></head><body><div id=\"root\"></div>"
            "<script>var data=[" + ("{'x':'padding to make the body large'}," * 60) +
            "];render(data);</script></body></html>")


def probe_config(**overrides) -> CrawlConfig:
    base = dict(engine=CrawlEngine.HTTPX, geo_probe_enabled=True)
    base.update(overrides)
    return CrawlConfig(**base)


async def run_probe(settings_for_tests, *, crawl_config=None, browser=None,
                    intent=None, domain=DOMAIN):
    config = crawl_config or probe_config()
    async with Fetcher(settings_for_tests, crawl_config=config, browser=browser) as fetcher:
        probe = GeoProbe(fetcher, config=settings_for_tests,
                          crawl_config=config, intent=intent or nyc())
        result = await probe.probe(domain, f"{BASE}/")
        result.browser_pages = fetcher.browser_pages_by_lane.get(BrowserLane.GEO.value, 0)
        return result


# ---------------------------------------------------------------------------
# 1-4: reading the homepage
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestHomepageLocation:
    @respx.mock
    async def test_new_york_homepage_is_exact_city(self, settings_for_tests):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.EXACT_CITY
        assert result.verdict.confidence is GeoConfidence.COMPANY_WEBSITE
        assert result.source_url.rstrip("/") == BASE
        assert result.pages_fetched == 1, "the homepage answered; stop there"

    @respx.mock
    async def test_albany_homepage_is_state(self, settings_for_tests):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(
            200, html=addressed("10 State St, Albany, NY 12207")))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.STATE
        assert result.verdict.tier is not GeoTier.EXACT_CITY

    @respx.mock
    async def test_los_angeles_homepage_is_out_of_area(self, settings_for_tests):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(
            200, html=addressed("500 S Grand Ave, Los Angeles, CA 90071")))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.OUT_OF_AREA

    @respx.mock
    async def test_no_address_anywhere_is_unknown(self, settings_for_tests):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=NO_ADDRESS))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.UNKNOWN
        assert result.city == "" and result.state == ""
        assert result.pages_fetched > 1, "should try the contact page before giving up"


# ---------------------------------------------------------------------------
# 5-6: falling through to /contact and /about
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestFallbackPages:
    @respx.mock
    async def test_contact_page_is_used_when_the_homepage_has_no_address(
        self, settings_for_tests
    ):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, html=NO_ADDRESS))
        respx.get(f"{BASE}/contact").mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.EXACT_CITY
        assert result.source_url.endswith("/contact")
        assert result.pages_fetched == 2

    @respx.mock
    async def test_about_page_is_used_when_neither_earlier_page_has_one(
        self, settings_for_tests
    ):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(200, html=NO_ADDRESS))
        respx.get(f"{BASE}/contact").mock(return_value=httpx.Response(404))
        respx.get(f"{BASE}/about").mock(return_value=httpx.Response(
            200, html=addressed("123 Main St, Brooklyn, NY 11201")))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.METRO_AREA
        assert result.source_url.endswith("/about")

    @respx.mock
    async def test_the_probe_stops_at_its_page_budget(self, settings_for_tests):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=NO_ADDRESS))
        result = await run_probe(settings_for_tests,
                                 crawl_config=probe_config(geo_probe_max_pages=2))
        assert result.pages_fetched == 2

    @respx.mock
    async def test_a_blocked_homepage_ends_the_probe_early(self, settings_for_tests):
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(403))
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=addressed("New York, NY 10018")))
        result = await run_probe(settings_for_tests)

        # Bot protection is applied site-wide, so one refused fetch is enough
        # to stop. The company stays UNKNOWN and therefore still deep-crawl
        # eligible under the default policy - nothing is lost, only deferred.
        assert result.verdict.tier is GeoTier.UNKNOWN
        assert result.pages_fetched == 1, "a refused homepage means the site refuses us"
        assert deep_crawl_allowed(result.verdict.tier, CrawlConfig()) is True


# ---------------------------------------------------------------------------
# 7: the company's own site beats the directory's address
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCompanySiteWinsOverDirectory:
    @respx.mock
    async def test_the_directorys_own_office_never_becomes_the_company_address(
        self, settings_for_tests
    ):
        """The bug that made every Manifest company look Washington DC."""
        respx.get(f"{BASE}/").mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))

        # The candidate arrived carrying the directory's address.
        candidate = BusinessCandidate(
            company_name="George Dimov CPA", domain=DOMAIN,
            website_url=f"{BASE}/", city="Washington", state="DC",
            postal_code="20036", profile_url="https://themanifest.com/company/x",
        )
        result = await run_probe(settings_for_tests)
        apply_probe(candidate, result)

        assert result.verdict.tier is GeoTier.EXACT_CITY
        assert result.city == "New York", "the company's own site is what counts"
        assert result.verdict.confidence is GeoConfidence.COMPANY_WEBSITE
        # The directory's DC values are not overwritten in place, but the
        # verdict that gates the crawl comes from the company's own page.
        assert "geo:exact_city" in candidate.relevance_reasons

    @respx.mock
    async def test_the_searched_city_is_never_the_answer(self, settings_for_tests):
        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=NO_ADDRESS))
        result = await run_probe(settings_for_tests)

        assert result.verdict.tier is GeoTier.UNKNOWN
        assert "new york" not in (result.city + result.verdict.matched_on).lower()


# ---------------------------------------------------------------------------
# 8: browser escalation, only when HTTP is insufficient
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestBrowserEscalation:
    @respx.mock
    async def test_a_js_shell_escalates_and_is_charged_to_the_geo_lane(
        self, settings_for_tests
    ):
        from test_phase4_crawler_engine import FakeBrowser

        respx.get(url__startswith=BASE).mock(
            return_value=httpx.Response(200, html=JS_SHELL))
        browser = FakeBrowser(html=addressed("1441 Broadway, New York, NY 10018"))

        result = await run_probe(
            settings_for_tests,
            crawl_config=probe_config(engine=CrawlEngine.AUTO),
            browser=browser,
        )

        assert browser.seen, "a client-rendered page must be escalated"
        assert result.verdict.tier is GeoTier.EXACT_CITY
        assert result.browser_pages >= 1, "escalation belongs to the geo lane"

    @respx.mock
    async def test_a_server_rendered_page_never_opens_a_browser(self, settings_for_tests):
        from test_phase4_crawler_engine import FakeBrowser

        respx.get(f"{BASE}/").mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))
        browser = FakeBrowser(html=NO_ADDRESS)

        result = await run_probe(
            settings_for_tests,
            crawl_config=probe_config(engine=CrawlEngine.AUTO),
            browser=browser,
        )

        assert browser.seen == [], "HTTP was enough; a browser page would be waste"
        assert result.browser_pages == 0


# ---------------------------------------------------------------------------
# 9-10: deep-crawl gating
# ---------------------------------------------------------------------------

class TestDeepCrawlGating:
    def test_qualified_tiers_always_crawl(self):
        config = CrawlConfig()
        for tier in (GeoTier.EXACT_CITY, GeoTier.METRO_AREA, GeoTier.STATE):
            assert deep_crawl_allowed(tier, config) is True

    def test_out_of_area_is_skipped_by_default(self):
        assert deep_crawl_allowed(GeoTier.OUT_OF_AREA, CrawlConfig()) is False

    def test_unknown_is_crawled_by_default(self):
        """A company that published no address may still be local."""
        assert deep_crawl_allowed(GeoTier.UNKNOWN, CrawlConfig()) is True

    def test_country_is_skipped_by_default(self):
        assert deep_crawl_allowed(GeoTier.COUNTRY, CrawlConfig()) is False

    def test_the_policy_is_configurable(self):
        loose = CrawlConfig(geo_deep_crawl_country=True, geo_deep_crawl_out_of_area=True)
        assert deep_crawl_allowed(GeoTier.COUNTRY, loose) is True
        assert deep_crawl_allowed(GeoTier.OUT_OF_AREA, loose) is True

        strict = CrawlConfig(geo_deep_crawl_unknown=False)
        assert deep_crawl_allowed(GeoTier.UNKNOWN, strict) is False
        assert deep_crawl_allowed(GeoTier.EXACT_CITY, strict) is True, (
            "policy must never be able to skip a proven in-area company"
        )

    def test_the_policy_reads_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("CRAWLER_GEO_DEEP_CRAWL_UNKNOWN", "false")
        monkeypatch.setenv("CRAWLER_GEO_DEEP_CRAWL_COUNTRY", "true")
        config = CrawlConfig(_env_file=None)
        assert deep_crawl_allowed(GeoTier.UNKNOWN, config) is False
        assert deep_crawl_allowed(GeoTier.COUNTRY, config) is True


class TestProbeStats:
    def _result(self, tier: GeoTier, *, browser: int = 0):
        from app.discovery.geo_probe import GeoProbeResult
        from app.discovery.geography import GeoVerdict

        return GeoProbeResult(domain="d.example", pages_fetched=1,
                              browser_pages=browser,
                              verdict=GeoVerdict(tier, GeoConfidence.COMPANY_WEBSITE))

    def test_counters_split_http_from_browser(self):
        stats = GeoProbeStats()
        stats.record(self._result(GeoTier.EXACT_CITY), eligible=True)
        stats.record(self._result(GeoTier.OUT_OF_AREA), eligible=False)
        stats.record(self._result(GeoTier.UNKNOWN, browser=1), eligible=True)

        data = stats.as_dict()
        assert data["geo_probe_attempted"] == 3
        assert data["geo_probe_http"] == 2
        assert data["geo_probe_browser"] == 1
        assert data["exact_city"] == 1
        assert data["out_of_area"] == 1
        assert data["deep_crawl_eligible"] == 2
        assert data["deep_crawl_skipped_out_of_area"] == 1

    def test_every_required_metric_is_present(self):
        data = GeoProbeStats().as_dict()
        for key in ("companies_discovered", "geo_probe_attempted", "geo_probe_http",
                     "geo_probe_browser", "exact_city", "metro_area", "state",
                     "country", "unknown", "out_of_area", "deep_crawl_eligible",
                     "deep_crawl_skipped_out_of_area"):
            assert key in data, f"missing metric: {key}"


class TestProbePathOrder:
    def test_the_cheapest_most_likely_page_comes_first(self):
        assert PROBE_PATHS[0] == "/"
        assert PROBE_PATHS[1] == "/contact"
        assert "/about" in PROBE_PATHS

    def test_apply_probe_only_fills_gaps(self):
        from app.discovery.geo_probe import GeoProbeResult
        from app.discovery.geography import GeoVerdict

        candidate = BusinessCandidate(company_name="A", domain="d.example",
                                      city="Brooklyn")
        apply_probe(candidate, GeoProbeResult(
            domain="d.example", city="New York", state="NY",
            verdict=GeoVerdict(GeoTier.EXACT_CITY, GeoConfidence.COMPANY_WEBSITE)))

        assert candidate.city == "Brooklyn", "an existing value is not overwritten"
        assert candidate.state == "NY", "an empty field is filled"


@pytest.mark.asyncio
class TestProbeMany:
    @respx.mock
    async def test_only_companies_with_a_domain_are_probed(self, settings_for_tests):
        respx.get(url__startswith=BASE).mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))
        config = probe_config()
        candidates = [
            BusinessCandidate(company_name="Has domain", domain=DOMAIN,
                              website_url=f"{BASE}/"),
            BusinessCandidate(company_name="No domain",
                              profile_url="https://d.example/x"),
        ]
        async with Fetcher(settings_for_tests, crawl_config=config) as fetcher:
            results = await GeoProbe(fetcher, config=settings_for_tests,
                                     crawl_config=config, intent=nyc()).probe_many(candidates)

        assert set(results) == {DOMAIN}

    @respx.mock
    async def test_the_company_budget_is_respected(self, settings_for_tests):
        respx.get(url__startswith="https://").mock(return_value=httpx.Response(
            200, html=addressed("1441 Broadway, New York, NY 10018")))
        config = probe_config(geo_probe_max_companies=2)
        candidates = [
            BusinessCandidate(company_name=f"F{i}", domain=f"firm{i}-demo.com",
                              website_url=f"https://firm{i}-demo.com/")
            for i in range(6)
        ]
        async with Fetcher(settings_for_tests, crawl_config=config) as fetcher:
            results = await GeoProbe(fetcher, config=settings_for_tests,
                                     crawl_config=config, intent=nyc()).probe_many(candidates)

        assert len(results) == 2

    @respx.mock
    async def test_one_dead_company_does_not_stop_the_batch(self, settings_for_tests):
        respx.get(url__startswith="https://dead-demo.com").mock(
            return_value=httpx.Response(500))
        respx.get(url__startswith="https://live-demo.com").mock(
            return_value=httpx.Response(200, html=addressed("New York, NY 10018")))
        config = probe_config()
        candidates = [
            BusinessCandidate(company_name="Dead", domain="dead-demo.com",
                              website_url="https://dead-demo.com/"),
            BusinessCandidate(company_name="Live", domain="live-demo.com",
                              website_url="https://live-demo.com/"),
        ]
        async with Fetcher(settings_for_tests, crawl_config=config) as fetcher:
            results = await GeoProbe(fetcher, config=settings_for_tests,
                                     crawl_config=config, intent=nyc()).probe_many(candidates)

        assert len(results) == 2
        assert results["live-demo.com"].verdict.tier is GeoTier.EXACT_CITY
        assert results["dead-demo.com"].verdict.tier is GeoTier.UNKNOWN


# ---------------------------------------------------------------------------
# 11: the probe cannot wedge the run
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestProbeTimeoutsAndCancellation:
    @respx.mock
    async def test_a_hung_company_times_out_as_unknown(self, settings_for_tests):
        """One tarpit site must not stall the whole geo stage.

        Past the per-company wall the company is recorded UNPROBED (UNKNOWN,
        error noted) and the batch moves on - it stays deep-crawl eligible
        under the default policy, so nothing is lost, only deferred.
        """
        async def hang(_request):
            await asyncio.sleep(30)
            return httpx.Response(200, html=NO_ADDRESS)

        respx.get(url__startswith="https://hung-demo.com").mock(side_effect=hang)
        respx.get(url__startswith="https://live-demo.com").mock(
            return_value=httpx.Response(200, html=addressed("New York, NY 10018")))

        settings = settings_for_tests.model_copy(
            update={"geo_probe_company_timeout": 0.2})
        config = probe_config()
        candidates = [
            BusinessCandidate(company_name="Hung", domain="hung-demo.com",
                              website_url="https://hung-demo.com/"),
            BusinessCandidate(company_name="Live", domain="live-demo.com",
                              website_url="https://live-demo.com/"),
        ]
        started = time.monotonic()
        async with Fetcher(settings, crawl_config=config) as fetcher:
            results = await GeoProbe(fetcher, config=settings, crawl_config=config,
                                     intent=nyc()).probe_many(candidates)

        assert time.monotonic() - started < 5, "the timeout must actually fire"
        assert results["hung-demo.com"].verdict.tier is GeoTier.UNKNOWN
        assert results["hung-demo.com"].error == "probe_timeout"
        assert deep_crawl_allowed(results["hung-demo.com"].verdict.tier, CrawlConfig()) is True
        assert results["live-demo.com"].verdict.tier is GeoTier.EXACT_CITY

    @respx.mock
    async def test_probe_concurrency_follows_max_parallel_domains(
        self, settings_for_tests
    ):
        """Probes parallelise like the crawl's domains, not its pages.

        The old cap was min(crawl_concurrency, 8), which throttled a wide
        probe to 8 companies however many domain slots the run had.
        """
        inflight = 0
        peak = 0

        async def tracked(_request):
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.02)
            inflight -= 1
            return httpx.Response(200, html=addressed("New York, NY 10018"))

        respx.get(url__startswith="https://").mock(side_effect=tracked)
        settings = settings_for_tests.model_copy(
            update={"max_parallel_domains": 2, "crawl_concurrency": 16})
        config = probe_config()
        candidates = [
            BusinessCandidate(company_name=f"F{i}", domain=f"firm{i}-demo.com",
                              website_url=f"https://firm{i}-demo.com/")
            for i in range(6)
        ]
        async with Fetcher(settings, crawl_config=config) as fetcher:
            results = await GeoProbe(fetcher, config=settings, crawl_config=config,
                                     intent=nyc()).probe_many(candidates)

        assert len(results) == 6
        assert peak <= 2, "concurrency must follow max_parallel_domains"

    @respx.mock
    async def test_cancellation_is_checked_between_paths_not_just_companies(
        self, settings_for_tests
    ):
        """A cancelled run must not sit through a company's remaining pages."""
        stop = False

        def responder(_request):
            nonlocal stop
            stop = True  # the cancel lands while the first page is in flight
            return httpx.Response(200, html=NO_ADDRESS)

        respx.get(url__startswith=BASE).mock(side_effect=responder)
        config = probe_config()
        async with Fetcher(settings_for_tests, crawl_config=config) as fetcher:
            probe = GeoProbe(fetcher, config=settings_for_tests,
                             crawl_config=config, intent=nyc())
            result = await probe.probe(DOMAIN, f"{BASE}/", should_stop=lambda: stop)

        assert result.pages_fetched == 1, "the /contact and /about fetches must be skipped"
        assert result.verdict.tier is GeoTier.UNKNOWN
