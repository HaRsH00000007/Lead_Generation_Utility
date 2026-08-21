"""PHASE 2 - input routing at the API, and the custom source-discovery engine.

The guarantee under test: a search-engine URL is read as *intent* and the
engine is never requested. Every test in TestNoSearchEngineIsEverFetched asserts
that at the HTTP layer, not just at the routing layer - respx fails the test if
any request reaches google.com at all.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.discovery.models import InputKind, ScraperType, SourceType
from app.discovery.query_expander import expand, location_variants, synonyms_for
from app.discovery.query_parser import parse_query
from app.discovery.source_discovery import build_tasks, fill_template, slugify
from app.discovery.source_registry import (
    SourceRegistry,
    load_registry,
    source_from_dict,
    source_to_dict,
)
from app.discovery.source_selector import excluded_sources, score_source, select_sources
from app.source.analyzer import analyze_input, route_input
from app.scrapers import DirectoryScraper, GenericPublicPageScraper, build_scraper, scraper_class_for
from app.scrapers.pagination import (
    is_paginated,
    page_number_of,
    paginate,
    synthesize_pagination,
    with_page,
)

# The three inputs from the specification.
TEST_1_QUERY = "Law firms in New York City"
TEST_2_GOOGLE_URL = "https://www.google.com/search?q=Law+firms+in+New+York+City"
TEST_3_WEBPAGE = "https://www.chambers-associate.com/law-firms/new-yorks-top-law-firms"


# ---------------------------------------------------------------------------
# The three specified tests
# ---------------------------------------------------------------------------

class TestTheThreeSpecifiedInputs:
    def test_1_plain_text_is_a_search_query(self):
        parsed = analyze_input(TEST_1_QUERY)
        assert parsed.kind is InputKind.SEARCH_QUERY
        assert parsed.query == TEST_1_QUERY
        assert parsed.needs_discovery is True

    def test_2_google_url_is_a_search_url_with_the_intent_extracted(self):
        parsed = analyze_input(TEST_2_GOOGLE_URL)
        assert parsed.kind is InputKind.SEARCH_URL
        assert parsed.query == "Law firms in New York City"
        assert parsed.source_label == "Google Search URL"
        assert parsed.needs_discovery is True
        assert parsed.error == ""

    def test_3_directory_url_is_a_public_webpage(self):
        parsed = analyze_input(TEST_3_WEBPAGE)
        assert parsed.kind is InputKind.DIRECT_WEBPAGE
        assert parsed.needs_discovery is False
        assert parsed.url == TEST_3_WEBPAGE

    def test_query_and_google_url_produce_identical_intent(self):
        assert analyze_input(TEST_1_QUERY).intent.as_dict() == \
               analyze_input(TEST_2_GOOGLE_URL).intent.as_dict()

    def test_intent_for_the_specified_query(self):
        intent = parse_query(TEST_1_QUERY)
        assert intent.city == "new york city"
        assert intent.industry == "legal"
        assert intent.business_type == "law firms"
        assert intent.country == "US"
        assert intent.state == ""          # "in" must not be read as Indiana


# ---------------------------------------------------------------------------
# The regression that started this: ROBOTS_BLOCKED on a Google URL
# ---------------------------------------------------------------------------

class TestNoSearchEngineIsEverFetched:
    """respx has no route for google.com, so any request raises and fails."""

    @respx.mock
    def test_analyze_of_a_google_url_makes_no_request(self, api_client):
        response = api_client.post("/api/leadgen/analyze", json={"input": TEST_2_GOOGLE_URL})
        assert response.status_code == 200
        body = response.json()

        assert body["input_kind"] == "SEARCH_URL"
        assert body["source_label"] == "Google Search URL"
        assert body["search_query"] == "Law firms in New York City"
        assert body["status"] == "Search intent extracted successfully."
        assert body["fetched"] is False
        assert body["needs_discovery"] is True
        # The reported failure mode must be gone.
        assert "ROBOTS_BLOCKED" not in response.text
        assert respx.calls.call_count == 0

    @respx.mock
    def test_analyze_of_a_plain_query_makes_no_request(self, api_client):
        body = api_client.post("/api/leadgen/analyze", json={"input": TEST_1_QUERY}).json()
        assert body["input_kind"] == "SEARCH_QUERY"
        assert body["fetched"] is False
        assert respx.calls.call_count == 0

    @respx.mock
    def test_analyze_plans_sources_and_queries_offline(self, api_client):
        body = api_client.post("/api/leadgen/analyze", json={"input": TEST_2_GOOGLE_URL}).json()
        assert len(body["expanded_queries"]) > 5
        assert body["planned_sources"], "a legal query should select at least one source"
        assert all("google" not in url for url in body["entry_urls"])
        assert respx.calls.call_count == 0

    @respx.mock
    def test_creating_a_job_from_a_google_url_never_requests_google(self, api_client):
        response = api_client.post("/api/leadgen/jobs", json={"input": TEST_2_GOOGLE_URL})
        assert response.status_code == 202
        body = response.json()
        assert body["input_kind"] == "SEARCH_URL"
        assert body["search_query"] == "Law firms in New York City"
        assert body["search_engine"] == "google"
        for call in respx.calls:
            assert "google.com" not in str(call.request.url)

    @respx.mock
    def test_a_google_url_without_a_query_is_rejected_not_fetched(self, api_client):
        response = api_client.post("/api/leadgen/jobs", json={"input": "https://www.google.com/"})
        assert response.status_code == 400
        assert "no search query" in response.json()["detail"].lower()
        assert respx.calls.call_count == 0


# ---------------------------------------------------------------------------
# Direct-URL mode must be untouched
# ---------------------------------------------------------------------------

class TestDirectUrlModeStillWorks:
    @respx.mock
    def test_a_directory_url_is_fetched_and_analysed(self, api_client, directory_html):
        respx.get("https://legaldirectory-demo.org/search").mock(
            return_value=httpx.Response(200, html=directory_html)
        )
        body = api_client.post(
            "/api/leadgen/analyze",
            json={"input": "https://legaldirectory-demo.org/search"},
        ).json()

        assert body["input_kind"] == "DIRECT_WEBPAGE"
        assert body["fetched"] is True
        assert body["page"]["reachable"] is True
        assert body["page"]["candidate_domains"] >= 3

    @respx.mock
    def test_the_legacy_source_url_field_still_creates_a_job(self, api_client):
        response = api_client.post(
            "/api/leadgen/jobs",
            json={"source_url": "https://legaldirectory-demo.org/search"},
        )
        assert response.status_code == 202
        assert response.json()["input_kind"] == "DIRECT_WEBPAGE"

    def test_input_type_url_refuses_a_plain_phrase(self):
        parsed = route_input(TEST_1_QUERY, "url")
        assert parsed.kind is InputKind.INVALID

    def test_input_type_query_forces_a_phrase(self):
        parsed = route_input("chambers-associate.com", "query")
        assert parsed.kind is InputKind.SEARCH_QUERY

    def test_input_type_query_still_reads_a_google_url(self):
        parsed = route_input(TEST_2_GOOGLE_URL, "query")
        assert parsed.kind is InputKind.SEARCH_URL
        assert parsed.query == "Law firms in New York City"


# ---------------------------------------------------------------------------
# Query expansion
# ---------------------------------------------------------------------------

class TestQueryExpansion:
    def test_the_specified_query_expands_to_synonyms_and_locations(self):
        queries = {v.query for v in expand(parse_query(TEST_1_QUERY), limit=60)}
        joined = " | ".join(sorted(queries))

        for expected in ("law offices", "lawyers", "attorneys", "legal practices"):
            assert expected in joined, f"missing synonym: {expected}"
        for borough in ("manhattan", "brooklyn", "queens", "bronx"):
            assert borough in joined, f"missing sub-area: {borough}"
        assert "nyc" in joined

    def test_source_oriented_queries_are_generated(self):
        variations = expand(parse_query(TEST_1_QUERY), limit=60)
        source_terms = {v.query for v in variations if v.kind == "source"}
        joined = " | ".join(sorted(source_terms))
        assert "directory" in joined
        assert "new york city" in joined
        assert any("attorney" in q or "lawyer" in q for q in source_terms)

    def test_expansion_is_generic_not_hard_coded(self):
        """A completely different vertical and city must expand just as well."""
        queries = {v.query for v in expand(parse_query("dentists in Boston"), limit=40)}
        joined = " | ".join(sorted(queries))
        assert "dental" in joined
        assert "orthodontist" in joined
        assert "cambridge" in joined          # Boston sub-area
        assert "directory" in joined

    def test_synonyms_handle_singular_and_plural(self):
        assert "attorney" in synonyms_for("law firms")
        assert "attorney" in synonyms_for("law firm")
        assert synonyms_for("") == ()

    def test_an_unknown_business_type_still_yields_a_query(self):
        assert synonyms_for("falconry schools") == ("falconry school",)

    def test_no_location_yields_no_invented_location(self):
        assert location_variants(parse_query("law firms")) == []

    def test_expansion_is_deduplicated_and_ordered(self):
        variations = expand(parse_query(TEST_1_QUERY), limit=40)
        assert len({v.query.lower() for v in variations}) == len(variations)
        assert variations == sorted(variations, key=lambda v: (-v.weight, len(v.query)))

    def test_empty_intent_produces_nothing(self):
        assert expand(parse_query("")) == []


# ---------------------------------------------------------------------------
# Source registry and selection
# ---------------------------------------------------------------------------

class TestSourceRegistry:
    def test_the_builtin_registry_loads(self):
        registry = load_registry()
        assert len(registry) > 5
        assert registry.get("Chambers Associate") is not None

    def test_chambers_associate_is_a_legal_directory(self):
        source = load_registry().get("chambers associate")
        assert source.base_url == "https://www.chambers-associate.com"
        assert source.source_type is SourceType.INDUSTRY_DIRECTORY
        assert source.scraper_type is ScraperType.DIRECTORY
        assert "legal" in source.categories

    def test_bot_hostile_sources_are_disabled_with_a_reason(self):
        registry = load_registry()
        for name in ("Yelp", "Yellow Pages", "Avvo"):
            source = registry.get(name)
            assert source is not None
            assert source.enabled is False
            assert source.notes, f"{name} must explain why it is disabled"
        assert all(s.enabled for s in registry.enabled())

    def test_a_source_round_trips_through_json(self):
        original = load_registry().get("Chambers Associate")
        assert source_from_dict(source_to_dict(original)) == original

    def test_json_overrides_replace_a_builtin_by_name(self, tmp_path):
        path = tmp_path / "sources.json"
        path.write_text(
            '{"sources": [{"name": "Chambers Associate", '
            '"base_url": "https://example.org", "enabled": false}]}',
            encoding="utf-8",
        )
        registry = load_registry(path)
        source = registry.get("Chambers Associate")
        assert source.base_url == "https://example.org"
        assert source.enabled is False

    def test_a_broken_override_file_is_survivable(self, tmp_path):
        path = tmp_path / "sources.json"
        path.write_text("{not json", encoding="utf-8")
        assert len(load_registry(path)) > 5

    def test_an_invalid_entry_is_skipped_not_fatal(self, tmp_path):
        path = tmp_path / "sources.json"
        path.write_text('[{"name": "No URL"}, {"name": "Ok", "base_url": "https://ok.test"}]',
                        encoding="utf-8")
        registry = load_registry(path)
        assert registry.get("Ok") is not None
        assert registry.get("No URL") is None


class TestSourceSelection:
    def test_a_legal_query_selects_legal_sources_first(self):
        selected = select_sources(parse_query(TEST_1_QUERY))
        assert selected, "expected at least one source"
        assert selected[0].definition.name == "Chambers Associate"
        assert "legal" in selected[0].definition.categories

    def test_a_wrong_industry_source_is_gated_out(self):
        registry = load_registry()
        dental = registry.get("American Dental Association Find-a-Dentist")
        scored = score_source(dental, parse_query(TEST_1_QUERY))
        assert scored.score == 0
        assert "industry_mismatch" in scored.reasons

    def test_a_wrong_country_source_is_gated_out(self):
        registry = load_registry()
        uk_only = registry.get("Law Society of England and Wales")
        scored = score_source(uk_only, parse_query(TEST_1_QUERY))
        assert scored.score == 0
        assert "region_mismatch" in scored.reasons

    def test_selection_adapts_to_a_different_vertical(self):
        names = [s.definition.name for s in select_sources(parse_query("dentists in Boston"))]
        assert "American Dental Association Find-a-Dentist" in names
        assert "Chambers Associate" not in names

    def test_skipped_sources_are_explained(self):
        skipped = {entry["name"]: entry for entry in excluded_sources(parse_query(TEST_1_QUERY))}
        assert skipped["Yelp"]["reason"] in ("unavailable", "disabled")
        assert skipped["Yelp"]["detail"]
        assert "American Dental Association Find-a-Dentist" in skipped

    def test_generalist_sources_survive_an_unknown_industry(self):
        assert select_sources(parse_query("businesses in Denver"))


class TestEntryUrlBuilding:
    def test_templates_are_filled_and_encoded(self):
        source = load_registry().get("Law Society of England and Wales")
        url = fill_template(
            source.search_url_template, source, query="law firms & co", city="new york city"
        )
        assert "law+firms+%26+co" in url
        assert "new+york+city" in url
        assert "{query}" not in url

    def test_a_path_placeholder_is_slugified_not_query_encoded(self):
        source = source_from_dict({
            "name": "T", "base_url": "https://t.test",
            "search_url_template": "{base}/companies/{query}.html",
        })
        url = fill_template(source.search_url_template, source, query="Law Firms/NYC")
        assert url == "https://t.test/companies/law-firms-nyc.html"

    def test_slugify(self):
        assert slugify("Law Firms in New York City") == "law-firms-in-new-york-city"

    def test_tasks_are_interleaved_across_sources(self):
        intent = parse_query(TEST_1_QUERY)
        sources = select_sources(intent)
        tasks = build_tasks(sources, expand(intent), intent, max_per_source=3, limit=12)
        assert tasks
        assert len({t.url for t in tasks}) == len(tasks)
        assert len({t.source_name for t in tasks[: len(sources)]}) > 1

    def test_no_task_ever_points_at_a_search_engine(self):
        intent = parse_query(TEST_1_QUERY)
        tasks = build_tasks(select_sources(intent), expand(intent), intent)
        for task in tasks:
            assert not any(
                engine in task.url
                for engine in ("google.", "bing.", "duckduckgo.", "yahoo.", "yandex.")
            )


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------

class TestPagination:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://d.test/search?page=3", 3),
            ("https://d.test/search?q=x&p=12", 12),
            ("https://d.test/listings/page/7", 7),
            ("https://d.test/listings/p/2/", 2),
            ("https://d.test/listings", None),
            ("https://d.test/2024/report", None),
        ],
    )
    def test_page_numbers_are_recognised(self, url, expected):
        assert page_number_of(url) == expected

    @pytest.mark.parametrize(
        "url,number,expected",
        [
            ("https://d.test/s?page=1", 4, "https://d.test/s?page=4"),
            ("https://d.test/s/page/1", 9, "https://d.test/s/page/9"),
            ("https://d.test/s?q=law&page=2", 3, "https://d.test/s?q=law&page=3"),
        ],
    )
    def test_page_urls_are_rewritten(self, url, number, expected):
        assert with_page(url, number) == expected

    def test_offset_pagination_steps_by_the_proven_size(self):
        assert with_page("https://d.test/s?start=20", 3) == "https://d.test/s?start=40"

    def test_an_unpaginated_url_is_never_given_a_page(self):
        assert with_page("https://d.test/listings", 2) == ""
        assert synthesize_pagination("https://d.test/listings", count=5) == []
        assert is_paginated("https://d.test/listings") is False

    def test_rel_next_and_numbered_links_are_found(self, directory_html):
        from app.scraper.parser import parse

        base = "https://legaldirectory-demo.org/search?q=immigration+lawyers+chicago"
        page = parse(directory_html, base)
        found = paginate(page, base, limit=6)

        assert any("page=2" in url for url in found)
        assert any("page=3" in url for url in found)
        assert base not in found

    def test_pagination_is_synthesised_beyond_the_linked_window(self, directory_html):
        from app.scraper.parser import parse

        base = "https://legaldirectory-demo.org/search?q=immigration+lawyers+chicago"
        page = parse(directory_html, base)
        found = paginate(page, base, limit=10)

        # Only pages 2 and 3 are linked; the rest must be extrapolated.
        assert len(found) > 2
        assert any("page=5" in url for url in found)
        assert len(found) <= 10

    def test_pagination_can_be_disabled(self, directory_html):
        from app.scraper.parser import parse

        base = "https://legaldirectory-demo.org/search"
        page = parse(directory_html, base)
        assert paginate(page, base, limit=0) == []


# ---------------------------------------------------------------------------
# Scrapers
# ---------------------------------------------------------------------------

class TestScraperFactory:
    def test_each_scraper_type_maps_to_its_class(self):
        registry = load_registry()
        assert scraper_class_for(registry.get("Chambers Associate")) is DirectoryScraper
        assert scraper_class_for(None) is GenericPublicPageScraper

    def test_a_source_specific_scraper_can_override_the_default(self):
        from app.scrapers import register_scraper

        class MyScraper(DirectoryScraper):
            pass

        try:
            register_scraper("Chambers Associate", MyScraper)
            assert scraper_class_for(load_registry().get("Chambers Associate")) is MyScraper
        finally:
            from app.scrapers import _BY_SOURCE_NAME

            _BY_SOURCE_NAME.clear()


@pytest.mark.asyncio
class TestDirectoryScraper:
    async def _scrape(self, html, url, settings_for_tests, intent=None, max_pages=1):
        from app.scraper.fetcher import Fetcher

        async with Fetcher(settings_for_tests) as fetcher:
            scraper = DirectoryScraper(fetcher, config=settings_for_tests, intent=intent)
            return await scraper.discover(url, max_pages=max_pages)

    @respx.mock
    async def test_every_listing_becomes_a_business(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        result = await self._scrape(directory_html, url, settings_for_tests)
        names = {b.company_name for b in result.businesses}

        assert "Chicago Immigration Law Group" in names
        assert "Rivera & Associates Immigration Attorneys" in names
        assert len(result.businesses) >= 5

    @respx.mock
    async def test_company_websites_and_profiles_are_separated(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        result = await self._scrape(directory_html, url, settings_for_tests)
        by_name = {b.company_name: b for b in result.businesses}
        firm = by_name["Chicago Immigration Law Group"]

        assert firm.domain == "chicagoimmigration-law.com"
        assert firm.website_url.startswith("https://www.chicagoimmigration-law.com")
        assert firm.profile_url.endswith("/biz/chicago-immigration-law-group")
        assert firm.phone
        assert "Chicago" in firm.address

    @respx.mock
    async def test_tracking_parameters_are_stripped_from_websites(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        result = await self._scrape(directory_html, url, settings_for_tests)
        rivera = next(b for b in result.businesses if "Rivera" in b.company_name)
        assert "utm_source" not in rivera.website_url
        assert rivera.domain == "rivera-immigration.net"

    @respx.mock
    async def test_social_and_directory_links_are_not_businesses(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        result = await self._scrape(directory_html, url, settings_for_tests)
        domains = {b.domain for b in result.businesses}
        assert "facebook.com" not in domains
        assert "twitter.com" not in domains
        assert "legaldirectory-demo.org" not in domains

    @respx.mock
    async def test_off_topic_listings_score_below_on_topic_ones(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        intent = parse_query("immigration law firms in Chicago")
        result = await self._scrape(directory_html, url, settings_for_tests, intent=intent)
        by_name = {b.company_name: b for b in result.businesses}

        assert by_name["Chicago Immigration Law Group"].relevance > \
               by_name["Bright Spark Marketing Agency"].relevance

    @respx.mock
    async def test_emails_printed_on_the_listing_are_harvested(self, directory_html, settings_for_tests):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))

        result = await self._scrape(directory_html, url, settings_for_tests)
        emails = {hit.email for ex in result.extractions for hit in ex.emails}
        assert "intake@chicagoimmigration-law.com" in emails

    @respx.mock
    async def test_pagination_is_followed(self, directory_html, settings_for_tests):
        base = "https://legaldirectory-demo.org/search"
        route = respx.get(url__startswith=base).mock(
            return_value=httpx.Response(200, html=directory_html)
        )

        result = await self._scrape(directory_html, base, settings_for_tests, max_pages=3)

        assert result.pages_processed == 3, "page 1 plus two further pages"
        assert route.call_count == 3
        fetched = [str(call.request.url) for call in respx.calls]
        assert any("page=2" in url for url in fetched)

    @respx.mock
    async def test_a_robots_blocked_source_is_reported_not_bypassed(self, settings_for_tests):
        url = "https://blocked-directory-demo.org/listings"
        respx.get(url).mock(return_value=httpx.Response(403))

        result = await self._scrape("", url, settings_for_tests)
        assert result.blocked is True
        assert result.businesses == []
        assert result.error


@pytest.mark.asyncio
class TestStructuredDataExtraction:
    @respx.mock
    async def test_json_ld_listings_are_read(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        html = """
        <html><head><title>Firm directory</title></head><body>
        <h1>Law firms in New York</h1>
        <p>Browse verified firms published with structured data on this page.</p>
        <script type="application/ld+json">
        {"@type": "ItemList", "itemListElement": [
          {"@type": "ListItem", "item": {
             "@type": "LegalService", "name": "Fenwick & Marsh LLP",
             "url": "https://fenwickmarsh-demo.com",
             "telephone": "+1 212-555-0180",
             "address": {"@type": "PostalAddress", "streetAddress": "1 Wall St",
                         "addressLocality": "New York", "addressRegion": "NY",
                         "postalCode": "10005"}}}]}
        </script>
        </body></html>
        """
        url = "https://structured-demo.org/firms"
        respx.get(url).mock(return_value=httpx.Response(200, html=html))

        async with Fetcher(settings_for_tests) as fetcher:
            result = await DirectoryScraper(fetcher, config=settings_for_tests).discover(url)

        firm = next(b for b in result.businesses if b.company_name == "Fenwick & Marsh LLP")
        assert firm.domain == "fenwickmarsh-demo.com"
        assert firm.city == "New York"
        assert firm.state == "NY"
        assert firm.postal_code == "10005"
        assert "json_ld" in firm.relevance_reasons


# ---------------------------------------------------------------------------
# The engine end to end, against fake sources
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestDiscoveryEngine:
    def _registry(self):
        return SourceRegistry((
            source_from_dict({
                "name": "Demo Legal Directory",
                "base_url": "https://legaldirectory-demo.org",
                "source_type": "INDUSTRY_DIRECTORY",
                "scraper_type": "directory",
                "categories": ["legal"],
                "regions": ["US"],
                "supports_search": True,
                "search_url_template": "{base}/search?q={query}",
                "priority": 90,
            }),
        ))

    async def test_plan_is_entirely_offline(self, settings_for_tests):
        from app.discovery.engine import DiscoveryEngine

        with respx.mock:
            engine = DiscoveryEngine(config=settings_for_tests, registry=self._registry())
            plan = engine.plan(parse_query(TEST_1_QUERY))
            assert respx.calls.call_count == 0

        assert plan.stats.queries_generated > 0
        assert plan.stats.sources_selected == 1
        assert plan.tasks

    @respx.mock
    async def test_discovery_finds_businesses_from_a_registered_source(
        self, directory_html, settings_for_tests
    ):
        from app.discovery.engine import DiscoveryEngine
        from app.scraper.fetcher import Fetcher

        respx.get(url__startswith="https://legaldirectory-demo.org").mock(
            return_value=httpx.Response(200, html=directory_html)
        )

        async with Fetcher(settings_for_tests) as fetcher:
            engine = DiscoveryEngine(fetcher, config=settings_for_tests, registry=self._registry())
            outcome = await engine.discover(parse_query("immigration law firms in Chicago"))

        assert outcome.stats.sources_scanned > 0
        assert outcome.stats.unique_businesses >= 5
        assert "chicagoimmigration-law.com" in outcome.domains
        assert all("google" not in t.url for t in outcome.tasks)

    @respx.mock
    async def test_the_same_business_from_two_sources_is_merged(self, settings_for_tests):
        from app.discovery.engine import DiscoveryEngine
        from app.scraper.fetcher import Fetcher

        html_a = """<html><head><title>Directory A</title></head><body>
        <h1>Law firms in New York City</h1>
        <div class="listing">
            <h2>Acme Law</h2><a href="https://acmelaw-demo.com/">Website</a>
        </div></body></html>"""
        html_b = """<html><head><title>Directory B</title></head><body>
        <h1>Law firms in New York City</h1>
        <div class="listing">
            <h2>Acme Law LLP</h2><a href="https://acmelaw-demo.com/">Website</a>
            <p>10 Main St, New York</p><p>(212) 555-0101</p>
        </div></body></html>"""

        respx.get(url__startswith="https://source-a-demo.org").mock(
            return_value=httpx.Response(200, html=html_a))
        respx.get(url__startswith="https://source-b-demo.org").mock(
            return_value=httpx.Response(200, html=html_b))

        registry = SourceRegistry((
            source_from_dict({"name": "A", "base_url": "https://source-a-demo.org",
                              "scraper_type": "directory", "categories": ["legal"]}),
            source_from_dict({"name": "B", "base_url": "https://source-b-demo.org",
                              "scraper_type": "directory", "categories": ["legal"]}),
        ))

        async with Fetcher(settings_for_tests) as fetcher:
            engine = DiscoveryEngine(fetcher, config=settings_for_tests, registry=registry)
            outcome = await engine.discover(parse_query("law firms in New York City"))

        acme = [b for b in outcome.businesses if b.domain == "acmelaw-demo.com"]
        assert len(acme) == 1, "the same domain must not appear twice"
        assert acme[0].phone, "details from the second source should fill the gaps"

    @respx.mock
    async def test_a_blocked_source_is_recorded_and_the_run_continues(self, settings_for_tests):
        from app.discovery.engine import DiscoveryEngine
        from app.scraper.fetcher import Fetcher

        respx.get(url__startswith="https://blocked-demo.org").mock(
            return_value=httpx.Response(403))
        respx.get(url__startswith="https://open-demo.org").mock(
            return_value=httpx.Response(200, html="""<html>
            <head><title>Open directory</title></head><body>
            <h1>Law firms in New York City</h1>
            <div class="listing">
                <h2>Working Firm</h2><a href="https://workingfirm-demo.com/">Website</a>
            </div></body></html>"""))

        registry = SourceRegistry((
            source_from_dict({"name": "Blocked", "base_url": "https://blocked-demo.org",
                              "scraper_type": "directory", "categories": ["legal"]}),
            source_from_dict({"name": "Open", "base_url": "https://open-demo.org",
                              "scraper_type": "directory", "categories": ["legal"]}),
        ))

        async with Fetcher(settings_for_tests) as fetcher:
            engine = DiscoveryEngine(fetcher, config=settings_for_tests, registry=registry)
            outcome = await engine.discover(parse_query("law firms in New York City"))

        assert outcome.stats.blocked_sources > 0
        assert "workingfirm-demo.com" in outcome.domains
        assert any(s["reason"] == "blocked" for s in outcome.skipped_sources)
        assert any("does not bypass" in note for note in outcome.notes)

    @respx.mock
    async def test_a_profile_page_resolves_the_company_website(self, settings_for_tests):
        from app.discovery.engine import DiscoveryEngine
        from app.scraper.fetcher import Fetcher

        listing = """<html><head><title>Profile directory</title></head><body>
        <h1>Immigration law firms in New York City</h1>
        <div class="listing">
            <h2><a href="/biz/hidden-firm">Hidden Firm LLP</a></h2>
            <p>Immigration law practice serving New York City.</p>
        </div></body></html>"""
        profile = """<html><head><title>Hidden Firm LLP</title></head><body>
            <h1>Hidden Firm LLP</h1>
            <p>Immigration law practice serving New York City.</p>
            <a href="https://hiddenfirm-demo.com/">Visit Website</a></body></html>"""

        respx.get("https://profile-demo.org/biz/hidden-firm").mock(
            return_value=httpx.Response(200, html=profile))
        respx.get(url__startswith="https://profile-demo.org").mock(
            return_value=httpx.Response(200, html=listing))

        registry = SourceRegistry((
            source_from_dict({"name": "P", "base_url": "https://profile-demo.org",
                              "scraper_type": "directory", "categories": ["legal"]}),
        ))

        async with Fetcher(settings_for_tests) as fetcher:
            engine = DiscoveryEngine(fetcher, config=settings_for_tests, registry=registry)
            outcome = await engine.discover(parse_query("immigration law firms in New York City"))

        hidden = next(b for b in outcome.businesses if "Hidden Firm" in b.company_name)
        assert hidden.domain == "hiddenfirm-demo.com"
        assert "profile_resolved" in hidden.relevance_reasons

    async def test_no_matching_source_is_explained_not_silent(self, settings_for_tests):
        from app.discovery.engine import DiscoveryEngine

        registry = SourceRegistry((
            source_from_dict({"name": "Dental only", "base_url": "https://dental-demo.org",
                              "categories": ["healthcare"]}),
        ))
        engine = DiscoveryEngine(config=settings_for_tests, registry=registry)
        plan = engine.plan(parse_query(TEST_1_QUERY))

        assert plan.sources == []
        assert plan.notes
        assert "sources.json" in plan.notes[0]


class TestRpoAndAccountingDiscovery:
    def test_parse_rpo_query(self):
        intent = parse_query("RPO companies in New York City")
        assert intent.industry == "recruitment"
        assert intent.business_type == "rpo companies"
        assert intent.city == "new york city"

    def test_parse_outsourced_accounting_query(self):
        intent = parse_query("Outsourced accounting firms in Chicago")
        assert intent.industry == "accounting"
        assert intent.city == "chicago"

    def test_select_sources_for_rpo(self):
        intent = parse_query("RPO companies in New York City")
        sources = select_sources(intent)
        names = [s.name for s in sources]
        # Clutch was measured returning HTTP 403 over HTTP *and* failing to
        # render in the browser (2026-08-21), so its entries are disabled and no
        # longer selectable. The assertion is unchanged in intent - an RPO query
        # must still reach real staffing/recruiting directories - only the names
        # are corrected to sources that exist and are enabled.
        assert any(n in names for n in (
            "The Manifest - Recruiting",
            "The Manifest - HR Outsourcing",
            "GoodFirms - HR & Staffing",
        )), f"no staffing/recruiting source selected for an RPO query: {names}"

    def test_select_sources_for_accounting(self):
        intent = parse_query("Outsourced accounting firms in Chicago")
        sources = select_sources(intent)
        names = [s.name for s in sources]
        assert any(n in names for n in ("CPA Directory", "Accounting Today Top Firms", "Clutch - Accounting"))

