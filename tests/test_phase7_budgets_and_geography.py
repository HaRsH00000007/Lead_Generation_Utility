"""PHASE 7 - per-stage browser budgets, and honest lead geography.

Both behaviours here were written against measured failures in the accounting
benchmark:

* one global browser budget was spent by directory listing pages, so 2,524
  discovered profiles produced 65 fetches and 47 company domains;
* every lead was stamped with the searched city, producing rows that read
  "New York City, GB" for a firm in Harrow.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.crawler.config import BrowserLane, CrawlConfig
from app.scraper.fetcher import Fetcher, browser_lane, current_browser_lane
from app.scraper.normalizer import (
    AREA_UNKNOWN,
    IN_AREA,
    OUT_OF_AREA,
    classify_area,
)


# ---------------------------------------------------------------------------
# budget lanes
# ---------------------------------------------------------------------------

class TestBrowserBudgetLanes:
    def test_each_stage_has_its_own_budget(self):
        config = CrawlConfig(
            directory_browser_pages=10,
            profile_browser_pages=500,
            company_browser_pages=25,
        )
        assert config.browser_pages_for(BrowserLane.DIRECTORY) == 10
        assert config.browser_pages_for(BrowserLane.PROFILE) == 500
        assert config.browser_pages_for(BrowserLane.COMPANY) == 25
        # Anything outside the pipeline is bounded only by the run ceiling.
        assert config.browser_pages_for(BrowserLane.DEFAULT) == config.max_browser_pages_per_run

    def test_profile_stage_gets_the_largest_default_share(self):
        """The stage that produces company websites must not be the smallest."""
        config = CrawlConfig()
        assert config.profile_browser_pages > config.directory_browser_pages
        assert config.profile_browser_pages > config.company_browser_pages

    def test_lane_is_scoped_to_the_block(self):
        assert current_browser_lane() == BrowserLane.DEFAULT.value
        with browser_lane(BrowserLane.PROFILE):
            assert current_browser_lane() == BrowserLane.PROFILE.value
            with browser_lane(BrowserLane.COMPANY):
                assert current_browser_lane() == BrowserLane.COMPANY.value
            assert current_browser_lane() == BrowserLane.PROFILE.value
        assert current_browser_lane() == BrowserLane.DEFAULT.value

    def test_a_spent_directory_budget_leaves_profiles_untouched(self, settings_for_tests):
        """The regression this whole change exists for.

        Listing pages exhausting their allowance must not stop the profile
        stage from rendering - that is exactly what produced 65 profile
        fetches out of 2,524 discovered.
        """
        config = CrawlConfig(directory_browser_pages=2, profile_browser_pages=50)
        fetcher = Fetcher(settings_for_tests, crawl_config=config)

        with browser_lane(BrowserLane.DIRECTORY):
            assert fetcher._browser_budget_left()
            fetcher._claim_browser_pages(2, BrowserLane.DIRECTORY.value)
            assert not fetcher._browser_budget_left()

        with browser_lane(BrowserLane.PROFILE):
            assert fetcher._browser_budget_left(), "profiles must keep their own budget"
            fetcher._claim_browser_pages(49, BrowserLane.PROFILE.value)
            assert fetcher._browser_budget_left()
            fetcher._claim_browser_pages(1, BrowserLane.PROFILE.value)
            assert not fetcher._browser_budget_left()

        assert fetcher.browser_pages_by_lane == {"directory": 2, "profile": 50}

    def test_the_run_ceiling_still_caps_everything(self, settings_for_tests):
        config = CrawlConfig(
            max_browser_pages_per_run=5,
            directory_browser_pages=100,
            profile_browser_pages=100,
        )
        fetcher = Fetcher(settings_for_tests, crawl_config=config)
        with browser_lane(BrowserLane.DIRECTORY):
            fetcher._claim_browser_pages(5, BrowserLane.DIRECTORY.value)
        with browser_lane(BrowserLane.PROFILE):
            assert not fetcher._browser_budget_left(), "run ceiling must still bind"

    def test_budgets_are_configurable_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("CRAWLER_DIRECTORY_BROWSER_PAGES", "7")
        monkeypatch.setenv("CRAWLER_PROFILE_BROWSER_PAGES", "1234")
        monkeypatch.setenv("CRAWLER_COMPANY_BROWSER_PAGES", "8")
        config = CrawlConfig()
        assert config.directory_browser_pages == 7
        assert config.profile_browser_pages == 1234
        assert config.company_browser_pages == 8

    @pytest.mark.asyncio
    @respx.mock
    async def test_a_blocked_source_is_recorded_not_bypassed(self, settings_for_tests):
        """Budgets do not authorise defeating a block.

        With escalation off there is no browser, and a 403 stays a 403: it is
        reported honestly rather than retried until it yields.
        """
        respx.get("https://blocked-demo.org/list").mock(return_value=httpx.Response(403))
        async with Fetcher(settings_for_tests, allow_escalation=False) as fetcher:
            with browser_lane(BrowserLane.DIRECTORY):
                result = await fetcher.fetch("https://blocked-demo.org/list")
        assert not result.ok
        assert result.status.value == "HTTP_403"
        assert fetcher.browser_pages == 0

    @pytest.mark.asyncio
    @respx.mock
    async def test_robots_is_still_obeyed_inside_a_lane(self, settings_for_tests):
        respx.get("https://polite-demo.org/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private"))
        config = settings_for_tests.model_copy(update={"respect_robots": True})
        async with Fetcher(config) as fetcher:
            with browser_lane(BrowserLane.PROFILE):
                result = await fetcher.fetch("https://polite-demo.org/private/profile")
        assert result.status.value == "ROBOTS_BLOCKED"
        assert fetcher.browser_pages == 0


# ---------------------------------------------------------------------------
# geography
# ---------------------------------------------------------------------------

class TestLeadGeography:
    def _classify(self, **company):
        return classify_area(
            search_city="new york city", search_state="", search_country="",
            company_address=company.pop("address", ""), **company,
        )

    def test_a_uk_firm_is_not_a_new_york_lead(self):
        """The measured bug: makesworth.co.uk was stored as 'New York City, GB'."""
        assert self._classify(
            company_city="", company_state="", company_country="GB",
            address="9 Headstone Road",
        ) == OUT_OF_AREA

    @pytest.mark.parametrize(
        "company",
        [
            {"company_city": "Warszawa", "company_state": "", "company_country": "PL"},
            {"company_city": "Dubai", "company_state": "", "company_country": "AE"},
            {"company_city": "Toronto", "company_state": "ON", "company_country": "CA"},
            {"company_city": "Tallinn", "company_state": "", "company_country": "EE"},
            {"company_city": "Austin", "company_state": "TX", "company_country": "US"},
        ],
    )
    def test_out_of_area_companies_are_flagged(self, company):
        assert self._classify(**company) == OUT_OF_AREA

    @pytest.mark.parametrize(
        "company",
        [
            {"company_city": "New York", "company_state": "NY", "company_country": "US"},
            {"company_city": "Brooklyn", "company_state": "NY", "company_country": "US"},
            {"company_city": "", "company_state": "NY", "company_country": "US"},
            {"company_city": "", "company_state": "", "company_country": "",
             "address": "500 Fifth Ave, New York, NY 10110"},
        ],
    )
    def test_in_area_companies_are_kept(self, company):
        assert self._classify(**company) == IN_AREA

    def test_no_published_location_is_unknown_not_out_of_area(self):
        """Silence is not evidence. Guessing here would fabricate a fact."""
        assert self._classify(
            company_city="", company_state="", company_country="", address="",
        ) == AREA_UNKNOWN

    def test_no_search_location_means_no_verdict(self):
        assert classify_area(
            company_city="Warszawa", company_state="", company_country="PL",
            search_city="", search_state="", search_country="",
        ) == AREA_UNKNOWN


class TestSearchCityIsNeverWrittenOntoTheCompany:
    def _lead(self, extraction_city="", extraction_country=""):
        from app.constants import ExtractionMethod
        from app.scraper.extractor import EmailHit, PageExtraction
        from app.scraper.normalizer import build_leads

        extraction = PageExtraction(
            url="https://makesworth.co.uk/our-team/",
            emails=[EmailHit(email="rajesh@makesworth.co.uk",
                             method=ExtractionMethod.MAILTO)],
            city=extraction_city,
            country=extraction_country,
            address="9 Headstone Road",
        )
        leads = build_leads(
            extraction,
            source_url="https://clutch.co/profile/makesworth",
            company_domain="makesworth.co.uk",
            intent_city="new york city",
            intent_state="",
            intent_country="US",
        )
        assert leads
        return leads[0]

    def test_company_city_stays_blank_when_the_page_gave_none(self):
        lead = self._lead()
        assert lead.city == "", "the searched city must not be written into City"
        assert lead.search_city == "new york city"

    def test_the_companys_own_city_is_kept(self):
        lead = self._lead(extraction_city="Harrow", extraction_country="GB")
        assert lead.city == "Harrow"
        assert lead.country == "GB"
        assert lead.search_city == "new york city"
        assert lead.area_match == OUT_OF_AREA

    def test_an_in_area_company_is_marked_in_area(self):
        lead = self._lead(extraction_city="New York", extraction_country="US")
        assert lead.area_match == IN_AREA


# ---------------------------------------------------------------------------
# the profile cache
# ---------------------------------------------------------------------------

class TestCachedProfilesAreActuallyUsed:
    """Regression: a cached profile's domain was read back and then dropped.

    ``apply_to_candidate`` only copies a website onto a candidate when the
    profile is marked resolved, and the cache path never set that flag. The
    measured effect: a rerun over the same directory read 721 cached company
    domains and queued zero of them.
    """

    def _candidate(self):
        from app.discovery.models import BusinessCandidate

        return BusinessCandidate(
            company_name="George Dimov CPA",
            profile_url="https://themanifest.com/company/george-dimov-cpa",
            source_name="The Manifest - Accounting",
            relevance=70,
        )

    def _cached(self, domain="dimovtax.com"):
        from app.scrapers.profile_resolver import ResolvedProfile

        return ResolvedProfile(
            profile_url="https://themanifest.com/company/george-dimov-cpa",
            company_name="George Dimov CPA",
            website_url=f"https://{domain}/" if domain else "",
            domain=domain,
            resolved=bool(domain),
            from_cache=True,
        )

    def test_a_cached_domain_reaches_the_candidate(self):
        from app.scrapers.profile_resolver import apply_to_candidate

        candidate = self._candidate()
        apply_to_candidate(candidate, self._cached())
        assert candidate.domain == "dimovtax.com", "the cached domain must be queued for crawling"
        assert "profile_resolved" in candidate.relevance_reasons

    def test_a_cached_profile_with_no_website_stays_unresolved(self):
        from app.scrapers.profile_resolver import apply_to_candidate

        candidate = self._candidate()
        apply_to_candidate(candidate, self._cached(domain=""))
        assert candidate.domain == ""

    def test_a_cache_hit_is_not_counted_as_a_failure(self):
        cached = self._cached()
        assert cached.from_cache is True
        assert cached.fetched is False
        # The engine's failure counter is "not fetched and not from cache".
        assert not (not cached.fetched and not cached.from_cache)
