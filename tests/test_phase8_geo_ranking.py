"""PHASE 8 - geographic ranking, and source configuration that cannot lie.

Measured failure this addresses: an accounting run over New York returned 8
in-area leads against 184 out-of-area. Extraction was fine; the *sources* are
global. Every accounting entry declared ``supports_location=True`` while no
template carried a ``{city}`` placeholder, so the location was silently dropped
and a NYC query opened a worldwide listing.

Two defences are tested here:

* configuration validation, so the contradiction cannot recur silently;
* candidate ranking, so the crawl budget goes to companies whose *published*
  location answers the query - without inventing a location for anyone, and
  without discarding companies that published none.

The fixtures are the real firms The Manifest returned for an NYC accounting
query on 2026-08-21.
"""

from __future__ import annotations

import pytest

from app.discovery.geography import (
    GeoConfidence,
    GeoTier,
    classify_candidate,
    classify_geography,
    rank_candidates,
    target_geography,
    tier_counts,
)
from app.discovery.models import BusinessCandidate, StructuredIntent
from app.discovery.source_registry import (
    SourceRegistry,
    audit_registry,
    default_registry,
    source_from_dict,
    validate_source,
)


def nyc() -> StructuredIntent:
    return StructuredIntent(raw_query="accounting firms in New York City",
                            industry="accounting", business_type="accounting firms",
                            city="new york city", state="", country="US")


def candidate(name, **kwargs) -> BusinessCandidate:
    return BusinessCandidate(company_name=name, **kwargs)


# ---------------------------------------------------------------------------
# Phase 1 - configuration cannot silently lie
# ---------------------------------------------------------------------------

class TestSourceValidation:
    def test_location_claim_without_a_placeholder_is_a_problem(self):
        source = source_from_dict({
            "name": "Global Directory", "base_url": "https://d.example",
            "category_url_template": "{base}/accounting",
            "supports_location": True,
        })
        problems = validate_source(source)
        assert problems, "the contradiction that caused 184 out-of-area leads must be caught"
        assert "supports_location=True" in problems[0]

    def test_a_genuine_location_template_is_accepted(self):
        source = source_from_dict({
            "name": "Local Directory", "base_url": "https://d.example",
            "search_url_template": "{base}/search?q={query}&city={city}",
            "supports_location": True, "supports_search": True,
        })
        assert validate_source(source) == []

    def test_a_placeholder_without_the_claim_is_also_flagged(self):
        source = source_from_dict({
            "name": "D", "base_url": "https://d.example",
            "category_url_template": "{base}/{city}/accounting",
            "supports_location": False,
        })
        assert any("supports_location=False" in p for p in validate_source(source))

    def test_search_claim_without_a_template_is_flagged(self):
        source = source_from_dict({
            "name": "D", "base_url": "https://d.example", "supports_search": True,
        })
        assert any("supports_search=True" in p for p in validate_source(source))

    def test_the_shipped_registry_is_coherent(self):
        """No enabled source may claim a capability its templates cannot honour."""
        problems = audit_registry(default_registry())
        assert problems == {}, f"incoherent sources: {problems}"

    def test_no_enabled_source_claims_location_it_cannot_deliver(self):
        for source in default_registry().enabled():
            templates = f"{source.search_url_template} {source.category_url_template}"
            if source.supports_location:
                assert "{city}" in templates or "{state}" in templates, (
                    f"{source.name} claims location support with no placeholder"
                )


# ---------------------------------------------------------------------------
# Phase 2 - tiers, from published evidence only
# ---------------------------------------------------------------------------

class TestGeoTiers:
    @pytest.mark.parametrize("city,state,country,address,expected", [
        # The one real NYC firm in the accounting listing.
        ("New York", "NY", "US", "1441 Broadway, New York, NY 10018", GeoTier.EXACT_CITY),
        # The outsourced-accounting firms that flooded the results.
        ("Noida", "", "India", "Sector 63, Noida, Uttar Pradesh, India", GeoTier.OUT_OF_AREA),
        ("Jaipur", "", "India", "Jaipur, Rajasthan, India", GeoTier.OUT_OF_AREA),
        ("Wroclaw", "", "Poland", "Wroclaw, Poland", GeoTier.OUT_OF_AREA),
        ("Makati", "", "Philippines", "Metro Manila, Philippines", GeoTier.OUT_OF_AREA),
        # Genuinely local, just not literally "New York".
        ("Brooklyn", "NY", "", "Brooklyn, NY 11201", GeoTier.METRO_AREA),
        ("Jersey City", "NJ", "US", "Jersey City, NJ 07302", GeoTier.METRO_AREA),
        # Same state, different city.
        ("Buffalo", "NY", "US", "Buffalo, NY 14201", GeoTier.STATE),
        # Same country, different state. A specific state was asked for, so
        # this is out of area - "accounting firms in New York City" is not
        # answered by an Illinois firm. COUNTRY is reserved for the case where
        # the company's state is unknown (see the ZIP-only test below).
        ("Chicago", "IL", "US", "Chicago, IL 60601", GeoTier.OUT_OF_AREA),
        # Nothing published at all.
        ("", "", "", "", GeoTier.UNKNOWN),
    ])
    def test_tier_from_published_location(self, city, state, country, address, expected):
        verdict = classify_geography(
            company_city=city, company_state=state, company_country=country,
            company_address=address, search_city="new york city",
        )
        assert verdict.tier is expected

    def test_unknown_is_not_out_of_area(self):
        """Absence of evidence is never evidence of being elsewhere."""
        verdict = classify_geography(company_address="", search_city="new york city")
        assert verdict.tier is GeoTier.UNKNOWN
        assert verdict.tier is not GeoTier.OUT_OF_AREA
        assert "no_published_location" in verdict.reasons

    def test_the_verdict_records_the_companys_own_text(self):
        verdict = classify_geography(
            company_city="Brooklyn", company_state="NY",
            company_address="Brooklyn, NY 11201", search_city="new york city",
        )
        assert "Brooklyn" in verdict.matched_on
        assert "new york city" not in verdict.matched_on.lower(), (
            "the searched city must never appear as the company's location"
        )

    def test_no_search_location_yields_no_verdict(self):
        assert classify_geography(company_city="Noida").tier is GeoTier.UNKNOWN

    def test_a_us_zip_alone_is_country_level_evidence(self):
        """A ZIP proves the country but names no state, so COUNTRY is the ceiling."""
        verdict = classify_geography(company_address="221 River St, 10005",
                                     search_city="new york city")
        assert verdict.tier is GeoTier.COUNTRY
        assert verdict.reasons == ["country"]

    def test_a_street_name_is_not_read_as_a_state(self):
        """'Indiana Avenue' must not make a firm an Indiana firm."""
        verdict = classify_geography(
            company_address="500 Indiana Avenue, Chicago, IL 60601",
            search_city="indianapolis", search_state="IN",
        )
        assert verdict.tier is not GeoTier.STATE

    def test_target_geography_expands_the_query_not_the_company(self):
        city, state, country = target_geography(search_city="new york city")
        assert (city, state, country) == ("new york city", "ny", "us")


class TestGeoConfidence:
    def test_a_listing_without_a_profile_is_directory_evidence(self):
        verdict = classify_candidate(
            candidate("A", city="New York", state="NY"), nyc())
        assert verdict.confidence is GeoConfidence.DIRECTORY_LISTING

    def test_a_resolved_profile_is_profile_evidence(self):
        verdict = classify_candidate(
            candidate("A", city="New York", profile_url="https://d.example/a"), nyc())
        assert verdict.confidence is GeoConfidence.COMPANY_PROFILE

    def test_no_location_means_unknown_confidence(self):
        verdict = classify_candidate(candidate("A"), nyc())
        assert verdict.confidence is GeoConfidence.UNKNOWN
        assert verdict.tier is GeoTier.UNKNOWN


# ---------------------------------------------------------------------------
# Ranking - where the budget actually gets spent
# ---------------------------------------------------------------------------

class TestRanking:
    def _mixed(self) -> list[BusinessCandidate]:
        """A realistic global listing: mostly offshore, a few local."""
        return [
            candidate("Whiz Consulting", city="Noida", country="India", relevance=90),
            candidate("MindSpace Outsourcing", city="Jaipur", country="India", relevance=88),
            candidate("getsix", city="Wroclaw", country="Poland", relevance=86),
            candidate("No Address Co", relevance=84),
            # Same country, wrong state - ranks below UNKNOWN, not above it.
            candidate("Chicago Firm", city="Chicago", state="IL", country="US", relevance=82),
            candidate("Buffalo CPA", city="Buffalo", state="NY", country="US", relevance=80),
            candidate("Brooklyn Books", city="Brooklyn", state="NY", relevance=78),
            candidate("George Dimov CPA", city="New York", state="NY", relevance=40),
        ]

    def test_the_local_firm_is_crawled_first_despite_lower_relevance(self):
        ranked = rank_candidates(self._mixed(), nyc())
        assert ranked[0][0].company_name == "George Dimov CPA"
        assert ranked[0][1].tier is GeoTier.EXACT_CITY

    def test_the_full_priority_order_is_respected(self):
        tiers = [v.tier for _, v in rank_candidates(self._mixed(), nyc())]
        assert tiers == sorted(tiers, key=lambda t: t.rank)
        assert tiers[0] is GeoTier.EXACT_CITY
        assert tiers[-1] is GeoTier.OUT_OF_AREA

    def test_a_budget_of_four_now_buys_qualified_companies(self):
        """The whole point: the same budget, spent on companies that qualify."""
        ranked = rank_candidates(self._mixed(), nyc())
        top4 = [c.company_name for c, _ in ranked[:4]]
        assert "George Dimov CPA" in top4
        assert "Brooklyn Books" in top4
        assert "Whiz Consulting" not in top4, "offshore firms must not consume the budget first"

        # Unranked, the first four would have been the offshore ones.
        unranked = [c.company_name for c in self._mixed()[:4]]
        assert "George Dimov CPA" not in unranked

    def test_unknown_outranks_out_of_area_but_not_qualified(self):
        ranked = rank_candidates(self._mixed(), nyc())
        names = [c.company_name for c, _ in ranked]
        assert names.index("No Address Co") > names.index("Brooklyn Books")
        assert names.index("No Address Co") < names.index("Whiz Consulting")
        # A wrong-state firm is out of area, so it also ranks below UNKNOWN.
        assert names.index("No Address Co") < names.index("Chicago Firm")

    def test_nothing_is_discarded(self):
        original = self._mixed()
        assert len(rank_candidates(original, nyc())) == len(original)

    def test_ties_fall_back_to_relevance(self):
        ranked = rank_candidates([
            candidate("Low", city="New York", relevance=10),
            candidate("High", city="New York", relevance=95),
        ], nyc())
        assert [c.company_name for c, _ in ranked] == ["High", "Low"]

    def test_ranking_never_mutates_the_candidate_location(self):
        blank = candidate("No Address Co")
        rank_candidates([blank], nyc())
        assert blank.city == "" and blank.state == "" and blank.country == "", (
            "ranking must not write the searched city onto a company"
        )

    def test_tier_counts_reports_the_whole_plan(self):
        counts = tier_counts([v for _, v in rank_candidates(self._mixed(), nyc())])
        assert counts["EXACT_CITY"] == 1
        assert counts["METRO_AREA"] == 1
        # Three offshore firms plus the Illinois one: a named state that is not
        # the searched state is out of area, not merely "same country".
        assert counts["OUT_OF_AREA"] == 4
        assert sum(counts.values()) == 8


class TestNoLocationIsEverFabricated:
    def test_a_company_with_no_address_keeps_none(self):
        verdict = classify_candidate(candidate("Anon"), nyc())
        assert verdict.matched_on == ""

    def test_an_offshore_company_is_not_relabelled(self):
        offshore = candidate("Whiz Consulting", city="Noida", country="India")
        verdict = classify_candidate(offshore, nyc())
        assert verdict.tier is GeoTier.OUT_OF_AREA
        assert offshore.city == "Noida", "the company's own city must survive ranking"
        assert "new york" not in verdict.matched_on.lower()


# ---------------------------------------------------------------------------
# Structured address parsing - the fix for both misclassifications
# ---------------------------------------------------------------------------

from app.discovery.address import (          # noqa: E402
    merge_address,
    normalize_country,
    normalize_state,
    parse_address,
)


class TestAddressParsing:
    @pytest.mark.parametrize("address,city,state,country,postal", [
        ("123 Broadway, New York, NY 10001", "New York", "NY", "US", "10001"),
        ("123 Main St, Brooklyn, NY 11201", "Brooklyn", "NY", "US", "11201"),
        # The state name must land in the state field, not the city field.
        ("Buffalo, New York 14201", "Buffalo", "NY", "US", "14201"),
        # "State St" is a street, and must not become the state.
        ("10 State St, Albany, NY 12207", "Albany", "NY", "US", "12207"),
        # "Indiana Avenue" is a street, and must not become Indiana.
        ("500 Indiana Avenue, Chicago, IL 60601", "Chicago", "IL", "US", "60601"),
        ("Los Angeles, CA", "Los Angeles", "CA", "US", ""),
        ("Wroclaw, Poland", "Wroclaw", "", "PL", ""),
        ("", "", "", "", ""),
    ])
    def test_components(self, address, city, state, country, postal):
        parsed = parse_address(address)
        assert parsed.city == city
        assert parsed.state == state
        assert parsed.country == country
        assert parsed.postal_code == postal

    def test_a_street_line_is_never_the_city(self):
        assert parse_address("10 State St, Albany, NY 12207").city == "Albany"
        assert parse_address("1441 Broadway, New York, NY").city == "New York"

    def test_an_unreadable_address_yields_nothing(self):
        for junk in ("", "   ", ",,,", "Contact us today"):
            parsed = parse_address(junk)
            assert parsed.state == "" and parsed.country == ""

    def test_explicit_fields_beat_the_parsed_line(self):
        """Structured data outranks free text and is never overwritten."""
        merged = merge_address(city="Brooklyn", state="NY",
                              address="somewhere unhelpful")
        assert merged.city == "Brooklyn"
        assert merged.state == "NY"


class TestStateNormalisation:
    @pytest.mark.parametrize("written,code", [
        ("NY", "NY"), ("ny", "NY"), ("New York", "NY"), ("new york", "NY"),
        ("CA", "CA"), ("ca", "CA"), ("California", "CA"), ("california", "CA"),
        ("IL", "IL"), ("Illinois", "IL"), ("Ontario", "ON"),
    ])
    def test_every_spelling_gives_one_code(self, written, code):
        assert normalize_state(written) == code

    def test_ny_and_new_york_are_interchangeable(self):
        assert normalize_state("NY") == normalize_state("New York") == "NY"

    def test_ca_and_california_are_interchangeable(self):
        assert normalize_state("CA") == normalize_state("California") == "CA"

    def test_an_unknown_region_is_not_invented(self):
        for value in ("Uttar Pradesh", "Mazowieckie", "", "ZZ"):
            assert normalize_state(value) == ""

    def test_country_normalisation(self):
        assert normalize_country("USA") == normalize_country("United States") == "US"
        assert normalize_country("India") == "IN"
        assert normalize_country("Atlantis") == ""


class TestTheTwoReportedDefects:
    """The exact cases that were wrong, kept as named regressions."""

    def test_buffalo_is_never_exact_city_for_a_new_york_city_search(self):
        verdict = classify_geography(company_address="Buffalo, New York 14201",
                                     search_city="new york city")
        assert verdict.tier is not GeoTier.EXACT_CITY, (
            "the state name 'New York' must not satisfy a city match"
        )
        assert verdict.tier is GeoTier.STATE

    def test_albany_is_recognised_as_the_searched_state(self):
        verdict = classify_geography(company_address="10 State St, Albany, NY 12207",
                                     search_city="new york city")
        assert verdict.tier is GeoTier.STATE
        assert verdict.reasons == ["state"]


class TestSpecifiedGeographyMatrix:
    """Every case named in the request, asserted verbatim."""

    @pytest.mark.parametrize("search_city,search_state,address,expected", [
        ("New York City", "", "123 Broadway, New York, NY 10001", GeoTier.EXACT_CITY),
        ("New York City", "", "123 Main St, Brooklyn, NY 11201", GeoTier.METRO_AREA),
        ("New York City", "", "10 State St, Albany, NY 12207", GeoTier.STATE),
        ("New York City", "", "Buffalo, New York 14201", GeoTier.STATE),
        ("New York City", "", "123 Main St, Los Angeles, CA 90001", GeoTier.OUT_OF_AREA),
        ("New York City", "", "", GeoTier.UNKNOWN),
        ("Los Angeles", "", "Los Angeles, CA", GeoTier.EXACT_CITY),
        ("", "California", "San Francisco, CA", GeoTier.STATE),
        ("", "California", "New York, NY", GeoTier.OUT_OF_AREA),
    ])
    def test_case(self, search_city, search_state, address, expected):
        verdict = classify_geography(company_address=address,
                                     search_city=search_city,
                                     search_state=search_state)
        assert verdict.tier is expected

    def test_no_case_ever_reports_the_searched_city_as_the_company_location(self):
        for address in ("Buffalo, New York 14201", "Wroclaw, Poland", ""):
            verdict = classify_geography(company_address=address,
                                         search_city="new york city")
            assert "new york city" not in verdict.matched_on.lower()


class TestTheSearchedCityIsNeverTheCompanys:
    """The defect that produced a false 100% EXACT_CITY on a live run.

    Every scraper used to stamp ``self.intent.city`` onto each candidate, so a
    firm in Prince Frederick, MD - and one in Tallinn, Estonia - classified as
    EXACT_CITY for a New York City search. Location must come only from the page.
    """

    def test_no_scraper_falls_back_to_the_searched_city(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent / "backend" / "app"
        offenders = []
        for path in list((root / "scrapers").glob("*.py")) + [root / "scraper" / "normalizer.py"]:
            text = path.read_text(encoding="utf-8")
            for marker in ("intent.city.title()", "intent_city.title()"):
                if marker in text:
                    offenders.append(f"{path.name}: {marker}")
        assert offenders == [], (
            f"the searched city is being written onto companies: {offenders}"
        )

    def test_a_directory_card_without_an_address_has_no_city(self, settings_for_tests):
        from app.discovery.models import StructuredIntent
        from app.scraper.parser import parse
        from app.scrapers.directory import DirectoryScraper

        html = """<html><body><h1>Accounting firms</h1>
        <div class="listing"><h2>Some Firm LLC</h2>
        <a class="website" href="https://somefirm-demo.com/">Visit Website</a></div>
        </body></html>"""
        intent = StructuredIntent(city="new york city", state="NY", country="US")
        scraper = DirectoryScraper(None, config=settings_for_tests, intent=intent)
        found = scraper.parse_listing(parse(html, "https://d-demo.org/accounting"),
                                     "https://d-demo.org/accounting")

        assert found, "the listing should still yield a candidate"
        for business in found:
            assert business.city == "", "a card with no address must have no city"
            assert business.state == ""

    def test_such_a_candidate_classifies_as_unknown_not_exact_city(self):
        from app.discovery.models import BusinessCandidate

        verdict = classify_candidate(BusinessCandidate(company_name="Some Firm"), nyc())
        assert verdict.tier is GeoTier.UNKNOWN
        assert verdict.tier is not GeoTier.EXACT_CITY
