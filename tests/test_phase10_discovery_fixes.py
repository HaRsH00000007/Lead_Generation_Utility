"""PHASE 10 - regressions for the audited discovery defects.

Each class pins one fix:

* pagination synthesises the *missing* middle pages when a "Last" link reveals
  the true page count, and never fabricates pages past that end;
* offset pagination steps by a measured step, not a guessed one;
* the per-page pagination budget is recomputed so links found on later pages
  still extend the walk;
* dead built-in sources (Clutch/The Manifest verticals) stay disabled;
* the name-fallback dedupe key is scoped by city/source;
* task exceptions inside the discovery gather are logged and counted;
* an all-caps query never invents a state out of the preposition "IN";
* address parsing knows Saint-cities and refuses uncorroborated trailing
  state codes ("New Delhi IN" is India, not Indiana).
"""

from __future__ import annotations

import logging

import httpx
import pytest
import respx

from app.discovery.address import parse_address
from app.discovery.models import BusinessCandidate
from app.discovery.query_parser import parse_query
from app.discovery.source_registry import SourceRegistry, load_registry, source_from_dict
from app.discovery.source_selector import select_sources
from app.scraper.parser import parse
from app.scrapers import DirectoryScraper
from app.scrapers.pagination import page_number_of, paginate, with_page


# ---------------------------------------------------------------------------
# 1. A "Last" link means: fill the gap, never go past the end
# ---------------------------------------------------------------------------

def _page_with_links(base: str, hrefs: list[tuple[str, str]]) -> object:
    anchors = "".join(f'<a href="{href}">{text}</a>' for href, text in hrefs)
    return parse(f"<html><body><nav>{anchors}</nav></body></html>", base)


class TestLastPageGap:
    BASE = "https://directory-demo.org/firms?page=1"

    def test_middle_pages_are_synthesised_up_to_the_known_last(self):
        page = _page_with_links(self.BASE, [
            ("/firms?page=2", "2"),
            ("/firms?page=3", "3"),
            ("/firms?page=50", "Last"),
        ])
        found = paginate(page, self.BASE, limit=10)
        numbers = {page_number_of(url) for url in found}

        assert {2, 3, 50} <= numbers, "the linked pages must survive"
        assert {4, 5, 6} <= numbers, "the gap before the last page is where the listings are"
        assert max(numbers) <= 50, "no page may be fabricated past the declared end"

    def test_nothing_is_generated_past_a_nearby_last_page(self):
        page = _page_with_links(self.BASE, [
            ("/firms?page=2", "2"),
            ("/firms?page=4", "Last"),
        ])
        found = paginate(page, self.BASE, limit=10)
        numbers = sorted(page_number_of(url) for url in found)

        assert numbers == [2, 3, 4], f"expected exactly pages 2-4, got {numbers}"


# ---------------------------------------------------------------------------
# 2. Offset steps are measured, not assumed
# ---------------------------------------------------------------------------

class TestOffsetStepInference:
    def test_a_lone_offset_of_zero_synthesises_nothing(self):
        # step 0 would generate the same URL forever; refusing is the fix.
        assert with_page("https://d.test/s?start=0", 2) == ""

    def test_a_proven_step_overrides_the_template_guess(self):
        assert with_page("https://d.test/s?start=0", 3, offset_step=25) == \
            "https://d.test/s?start=50"

    def test_the_step_is_read_from_two_observed_offsets(self):
        # Sitting on page 2 (start=20) with a next link to start=40: the step
        # is 20. The old code read the template's own offset (40) as the step
        # and synthesised start=80,120,... - skipping every other page.
        base = "https://directory-demo.org/s?start=20"
        page = _page_with_links(base, [("/s?start=40", "Next")])
        found = paginate(page, base, limit=5)

        assert any("start=40" in url for url in found)
        assert any("start=60" in url for url in found), \
            "the measured step of 20 must produce start=60 next"
        assert not any("start=0" in url for url in found)


# ---------------------------------------------------------------------------
# 3. The pagination budget is recomputed per fetched page
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestPaginationBudgetIsRecomputed:
    @respx.mock
    async def test_links_found_on_later_pages_extend_the_walk(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        base = "https://directory-demo.org/list"
        filler = (
            "<h1>Business directory</h1>"
            "<p>A public listing of firms with names, addresses and phone "
            "numbers, published for anyone to browse. Each page lists a "
            "handful of member businesses with their contact details.</p>"
            "<div class='listing'><h3>Alpha Advisors LLC</h3>"
            "<p>200 Main Street, Springfield. Phone (555) 010-2000.</p></div>"
        )
        page1 = f'<html><body>{filler}<a href="/list?page=2">2</a></body></html>'
        # Page 2 reveals the site's real forward link, in a shape page 1 never
        # showed. The old budget maths pinned ``remaining`` at 0 here and
        # dropped it, so when the synthesised page 3 turned out not to exist
        # the walk ended a page short.
        page2 = (f'<html><body>{filler}'
                 '<a rel="next" href="/list/more-results">Next</a></body></html>')
        more = f"<html><body>{filler}<p>End of results.</p></body></html>"

        # One dispatcher rather than four routes: a bare-path route would
        # otherwise shadow the query-string URLs.
        def serve(request):
            url = str(request.url)
            if url.endswith("page=2"):
                return httpx.Response(200, html=page2)
            if url.endswith("page=3"):
                return httpx.Response(404)
            if url.endswith("more-results"):
                return httpx.Response(200, html=more)
            return httpx.Response(200, html=page1)

        respx.route(host="directory-demo.org").mock(side_effect=serve)

        async with Fetcher(settings_for_tests) as fetcher:
            scraper = DirectoryScraper(fetcher, config=settings_for_tests)
            result = await scraper.discover(base, max_pages=3)

        fetched = [str(call.request.url) for call in respx.calls]
        assert any("more-results" in url for url in fetched), \
            "the link revealed on page 2 must be followed once budget frees up"
        assert result.pages_processed == 3, "the full page budget must be used"

    @respx.mock
    async def test_the_page_budget_is_never_exceeded(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        base = "https://directory-demo.org/list"
        # Every page links to five more; only max_pages may ever be fetched.
        html = (
            "<html><body><h1>Business directory</h1>"
            "<p>A public listing of firms with names, addresses and phone "
            "numbers, published for anyone to browse. Each page lists a "
            "handful of member businesses with their contact details.</p>"
            "<div class='listing'><h3>Alpha Advisors LLC</h3>"
            "<p>200 Main Street, Springfield. Phone (555) 010-2000.</p></div>"
            + "".join(f'<a href="/list?page={n}">{n}</a>' for n in range(2, 7))
            + "</body></html>"
        )
        route = respx.get(url__startswith=base).mock(
            return_value=httpx.Response(200, html=html)
        )

        async with Fetcher(settings_for_tests) as fetcher:
            scraper = DirectoryScraper(fetcher, config=settings_for_tests)
            result = await scraper.discover(base, max_pages=3)

        assert result.pages_processed == 3
        assert route.call_count == 3


# ---------------------------------------------------------------------------
# 4. Dead sources stay disabled
# ---------------------------------------------------------------------------

class TestDeadSourcesAreDisabled:
    DEAD = (
        "Clutch - Financial Advisory",
        "Clutch - HR Services",
        "The Manifest - Recruiting",
        "The Manifest - HR Outsourcing",
        "The Manifest - HR Consulting",
        "The Manifest - Benefits Consulting",
    )

    def test_the_six_dead_builtins_are_disabled_with_dated_notes(self):
        registry = load_registry()
        for name in self.DEAD:
            source = registry.get(name)
            assert source is not None, f"{name} vanished from the registry"
            assert source.enabled is False, f"{name} is dead and must stay disabled"
            assert "2026-08" in source.notes, f"{name} needs a dated note explaining why"

    def test_dead_sources_are_never_selected(self):
        for query in ("RPO companies in New York City",
                      "financial advisors in Chicago"):
            names = {s.name for s in select_sources(parse_query(query))}
            assert not (names & set(self.DEAD)), \
                f"disabled sources selected for {query!r}: {names & set(self.DEAD)}"


# ---------------------------------------------------------------------------
# 5. The name-fallback dedupe key is scoped
# ---------------------------------------------------------------------------

class TestNameKeyScoping:
    def test_same_name_in_different_cities_is_two_firms(self):
        boston = BusinessCandidate(company_name="Smith & Associates", city="Boston")
        denver = BusinessCandidate(company_name="Smith & Associates", city="Denver")
        assert boston.key() != denver.key()

    def test_same_name_from_different_sources_is_two_firms(self):
        a = BusinessCandidate(company_name="Smith & Associates", source_name="Clutch")
        b = BusinessCandidate(company_name="Smith & Associates", source_name="GoodFirms")
        assert a.key() != b.key()

    def test_same_name_same_city_still_merges(self):
        a = BusinessCandidate(company_name="Smith & Associates", city="Boston")
        b = BusinessCandidate(company_name="Smith & Associates", city="boston")
        assert a.key() == b.key()

    def test_domain_and_profile_keys_are_unchanged(self):
        assert BusinessCandidate(domain="Example.com", city="Boston").key() == "example.com"
        assert BusinessCandidate(
            profile_url="https://dir.test/p/1", city="Boston"
        ).key() == "https://dir.test/p/1"


# ---------------------------------------------------------------------------
# 6. Task exceptions are logged and counted, not swallowed
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestTaskExceptionsAreSurfaced:
    async def test_a_crashing_task_is_logged_and_counted(
        self, monkeypatch, caplog, settings_for_tests
    ):
        import app.discovery.engine as engine_mod
        from app.discovery.engine import DiscoveryEngine
        from app.scraper.fetcher import Fetcher

        registry = SourceRegistry((
            source_from_dict({"name": "Exploding Directory",
                              "base_url": "https://exploding-demo.org",
                              "scraper_type": "directory",
                              "categories": ["legal"]}),
        ))

        def boom(*args, **kwargs):
            raise RuntimeError("scraper construction failed")

        monkeypatch.setattr(engine_mod, "build_scraper", boom)

        async with Fetcher(settings_for_tests) as fetcher:
            engine = DiscoveryEngine(fetcher, config=settings_for_tests, registry=registry)
            with caplog.at_level(logging.ERROR, logger="app.discovery.engine"):
                outcome = await engine.discover(parse_query("law firms in New York City"))

        assert outcome.stats.failed_sources >= 1, \
            "a task that raised must be counted as a failed source"
        messages = [record.getMessage() for record in caplog.records]
        assert any("discovery.task_failed" in m and "Exploding Directory" in m
                   for m in messages), f"no structured failure log found in {messages}"


# ---------------------------------------------------------------------------
# 7. All-caps queries and ambiguous state abbreviations
# ---------------------------------------------------------------------------

class TestAllCapsStateParsing:
    def test_an_all_caps_query_is_not_indiana(self):
        intent = parse_query("SOFTWARE COMPANIES IN AUSTIN")
        assert intent.state == "", "'IN' here is a preposition, not Indiana"
        assert intent.city == "austin"

    def test_the_comma_form_still_wins_whatever_the_casing(self):
        assert parse_query("law firms in Nashville, IN").state == "IN"
        assert parse_query("LAW FIRMS IN CHICAGO, IL").state == "IL"

    def test_unambiguous_codes_still_parse_without_a_comma(self):
        assert parse_query("law firms in Chicago IL").state == "IL"

    def test_ambiguous_codes_need_the_comma(self):
        # "OR" without a comma reads as the conjunction, not Oregon.
        assert parse_query("Lawyers OR accountants in Chicago").state == ""


# ---------------------------------------------------------------------------
# 8. Address parsing: Saint-cities and uncorroborated trailing codes
# ---------------------------------------------------------------------------

class TestSaintCitiesAndTrailingCodes:
    def test_new_delhi_in_is_not_indiana(self):
        parsed = parse_address("New Delhi IN")
        assert parsed.state == "", "'IN' is India's ISO code here, not a US state"
        assert parsed.country != "US"

    def test_st_louis_with_zip_keeps_its_city(self):
        parsed = parse_address("St. Louis, MO 63101")
        assert parsed.city == "St. Louis"
        assert parsed.state == "MO"
        assert parsed.country == "US"
        assert parsed.postal_code == "63101"

    def test_carmel_indiana_still_works(self):
        parsed = parse_address("Carmel, IN 46032")
        assert parsed.state == "IN"
        assert parsed.country == "US"
        assert parsed.city == "Carmel"

    def test_saint_cities_are_places_not_streets(self):
        assert parse_address("St. Paul, MN").city == "St. Paul"
        assert parse_address("St Petersburg, FL 33701").city == "St Petersburg"

    def test_a_saint_street_is_still_a_street(self):
        # The house number and the trailing street word both mark this as a
        # street line, so the city comes from the next part over.
        parsed = parse_address("12 St. Charles Street, New Orleans, LA 70130")
        assert parsed.city == "New Orleans"

    def test_a_trailing_code_with_a_us_zip_is_corroborated(self):
        parsed = parse_address("Albany NY 12207")
        assert parsed.state == "NY"
        assert parsed.country == "US"

    def test_a_trailing_code_after_a_known_us_city_is_corroborated(self):
        parsed = parse_address("New York NY")
        assert parsed.state == "NY"
        assert parsed.country == "US"
