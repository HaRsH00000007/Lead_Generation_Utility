"""PHASE 1 - input routing, search-URL parsing and query -> intent parsing.

The central guarantee: a search-engine URL is read as *intent* and the engine
is never fetched. No robots.txt, CAPTCHA or access control is circumvented,
because no request is made to the engine at all.
"""

from __future__ import annotations

import pytest

from app.discovery.models import InputKind
from app.discovery.query_parser import parse_query
from app.source.analyzer import analyze_input, looks_like_url
from app.source.models import SearchEngine
from app.source.search_url import detect_engine, extract_query, is_search_results_url

# The exact URL the user reported as failing.
REPORTED_URL = (
    "https://www.google.com/search?q=immigration+law+firms+in+New+York+City"
    "&oq=immigration+law+firms+in+New+York+City&gs_lcrp=EgZjaHJvbWUyBggAEEUYOTIIC"
    "AEQABgWGB4yCAgCEAAYFhgeMg0IAxAAGIYDGIAEGIoFMg0IBBAAGIYDGIAEGIoFMg0IBRAAGIYDG"
    "IAEGIoF0gEHOTc5ajBqN6gCALACAA&sourceid=chrome&source=chrome.ob&ie=UTF-8"
)


class TestInputRouting:
    def test_plain_text_is_a_search_query(self):
        parsed = analyze_input("immigration law firms in New York City")
        assert parsed.kind is InputKind.SEARCH_QUERY
        assert parsed.query == "immigration law firms in New York City"

    def test_google_url_is_a_search_url(self):
        assert analyze_input(REPORTED_URL).kind is InputKind.SEARCH_URL

    def test_ordinary_page_is_a_direct_webpage(self):
        parsed = analyze_input("https://legaldirectory-demo.org/immigration/new-york")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE

    def test_bare_domain_is_a_direct_webpage(self):
        assert analyze_input("legaldirectory-demo.org/list").kind is InputKind.DIRECT_WEBPAGE

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("https://example.com/x", True),
            ("example.com", True),
            ("example.com/directory", True),
            ("immigration law firms in New York City", False),
            ("accounting firms chicago", False),
            ("dentists", False),
        ],
    )
    def test_looks_like_url(self, value, expected):
        assert looks_like_url(value) is expected

    def test_empty_input_is_invalid(self):
        assert analyze_input("   ").kind is InputKind.INVALID


class TestGoogleUrlNeverCrawled:
    def test_the_reported_url_yields_the_query_not_an_error(self):
        parsed = analyze_input(REPORTED_URL)
        assert parsed.kind is InputKind.SEARCH_URL
        assert parsed.engine is SearchEngine.GOOGLE
        assert parsed.query == "immigration law firms in New York City"
        assert parsed.error == ""

    def test_tracking_parameters_are_ignored(self):
        """gs_lcrp / ved / ei / sourceid must never leak into the query."""
        query = extract_query(REPORTED_URL)
        assert query == "immigration law firms in New York City"
        for junk in ("gs_lcrp", "EgZjaHJvbWUy", "chrome", "UTF-8", "sourceid"):
            assert junk not in query

    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://www.google.com/search?q=personal+injury+law+firms+in+Houston",
             "personal injury law firms in Houston"),
            ("https://www.google.com/search?q=accounting+firms+in+Chicago",
             "accounting firms in Chicago"),
            ("https://www.google.co.uk/search?q=solicitors+in+Manchester",
             "solicitors in Manchester"),
            ("https://www.bing.com/search?q=digital+marketing+agencies+in+Miami",
             "digital marketing agencies in Miami"),
            ("https://duckduckgo.com/?q=software+companies+in+Austin",
             "software companies in Austin"),
            ("https://search.yahoo.com/search?p=dentists+in+Phoenix",
             "dentists in Phoenix"),
        ],
    )
    def test_engines_and_queries(self, url, expected):
        assert extract_query(url) == expected
        assert is_search_results_url(url)

    def test_url_encoded_query_is_decoded(self):
        url = "https://www.google.com/search?q=caf%C3%A9s%20%26%20restaurants%20in%20Lyon"
        assert extract_query(url) == "cafés & restaurants in Lyon"

    def test_search_engine_homepage_is_rejected_with_guidance(self):
        parsed = analyze_input("https://www.google.com/")
        assert parsed.kind is InputKind.INVALID
        assert "search query" in parsed.error.lower()

    def test_non_engine_url_with_q_param_is_still_a_webpage(self):
        """A directory's own ?q= must not be mistaken for a search engine."""
        parsed = analyze_input("https://legaldirectory-demo.org/search?q=immigration")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE

    @pytest.mark.parametrize(
        "url,engine",
        [
            ("https://www.google.com/search?q=x", SearchEngine.GOOGLE),
            ("https://www.google.com.au/search?q=x", SearchEngine.GOOGLE),
            ("https://www.bing.com/search?q=x", SearchEngine.BING),
            ("https://duckduckgo.com/?q=x", SearchEngine.DUCKDUCKGO),
            ("https://www.ecosia.org/search?q=x", SearchEngine.ECOSIA),
            ("https://acmelaw.com/search?q=x", SearchEngine.UNKNOWN),
        ],
    )
    def test_engine_detection(self, url, engine):
        assert detect_engine(url) is engine


class TestQueryParsing:
    def test_full_intent_from_the_reported_query(self):
        intent = parse_query("immigration law firms in New York City")
        assert intent.industry == "legal"
        assert intent.business_type == "law firms"
        assert intent.service == "immigration"
        assert intent.city == "new york city"
        assert intent.country == "US"
        assert "immigration" in intent.keywords
        assert intent.confidence >= 70

    @pytest.mark.parametrize(
        "query,industry,business_type,city",
        [
            ("personal injury law firms in Houston", "legal", "law firms", "houston"),
            ("accounting firms in Chicago", "accounting", "accounting firms", "chicago"),
            ("digital marketing agencies in Miami", "marketing", "marketing agencies", "miami"),
            ("software companies in Austin", "technology", "software companies", "austin"),
            ("estate planning attorneys in Phoenix", "legal", "attorneys", "phoenix"),
            ("dentists in Boston", "healthcare", "dentists", "boston"),
            ("roofing companies in Denver", "construction", "roofing companies", "denver"),
        ],
    )
    def test_varied_queries(self, query, industry, business_type, city):
        intent = parse_query(query)
        assert intent.industry == industry
        assert intent.business_type == business_type
        assert intent.city == city

    def test_city_shorthand_is_expanded(self):
        assert parse_query("immigration lawyers NYC").city == "new york city"
        assert parse_query("startups in SF").city == "san francisco"

    def test_multiword_city_is_not_truncated(self):
        """'New York City' must not collapse to 'New York'."""
        assert parse_query("law firms in New York City").city == "new york city"
        assert parse_query("dentists in Salt Lake City").city == "salt lake city"

    def test_state_is_detected(self):
        intent = parse_query("law firms in Illinois")
        assert intent.state == "IL"

    def test_modifiers_are_separated_not_treated_as_business(self):
        intent = parse_query("best immigration lawyers near me in Chicago")
        assert "best" in intent.modifiers
        assert intent.business_type == "lawyers"
        assert intent.city == "chicago"

    def test_country_detection(self):
        assert parse_query("solicitors in London United Kingdom").country == "GB"

    def test_nothing_is_invented_for_a_vague_query(self):
        intent = parse_query("interesting things")
        assert intent.industry == ""
        assert intent.city == ""
        assert intent.business_type == ""

    def test_unknown_location_after_in_is_still_captured(self):
        intent = parse_query("law firms in Kalamazoo")
        assert intent.city == "kalamazoo"

    def test_empty_query(self):
        intent = parse_query("")
        assert intent.is_empty


class TestIntentPlumbing:
    def test_search_url_and_typed_query_produce_the_same_intent(self):
        from_url = analyze_input(REPORTED_URL).intent
        typed = analyze_input("immigration law firms in New York City").intent
        assert from_url.as_dict() == typed.as_dict()

    def test_parsed_source_serialises_for_the_ui(self):
        payload = analyze_input(REPORTED_URL).as_dict()
        assert payload["kind"] == "SEARCH_URL"
        assert payload["source_label"] == "Google Search URL"
        assert payload["query"] == "immigration law firms in New York City"
        assert payload["needs_discovery"] is True
        assert payload["search_intent"]["city"] == "new york city"


class TestStateAbbreviationPitfalls:
    @pytest.mark.parametrize(
        "query",
        [
            "law firms in New York City",
            "accounting firms in Chicago",
            "dentists in Boston",
            "movers in Denver",
        ],
    )
    def test_the_preposition_in_is_not_read_as_indiana(self, query):
        assert parse_query(query).state != "IN"

    @pytest.mark.parametrize(
        "query,expected",
        [
            ("law firms in Chicago, IL", "IL"),
            ("dentists in Austin, TX", "TX"),
            ("agencies in Miami, FL", "FL"),
            ("attorneys in Houston Texas", "TX"),
        ],
    )
    def test_real_state_abbreviations_still_work(self, query, expected):
        assert parse_query(query).state == expected

    def test_lowercase_english_words_are_not_states(self):
        # "or", "me", "at", "ok" all collide with state codes.
        for query in ("plumbers or electricians in Portland",
                      "dentists near me in Seattle",
                      "restaurants at Denver"):
            assert parse_query(query).state in ("", "OR", "WA", "CO")
