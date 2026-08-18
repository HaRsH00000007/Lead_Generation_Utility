"""Link discovery, prioritisation, source classification and intent inference."""

from __future__ import annotations

import pytest

from app.constants import LinkType, SourceType
from app.scraper.links import (
    build_candidates,
    classify_link,
    is_company_candidate,
    is_fetchable,
    normalize_url,
    score_link,
    unwrap_redirect,
)
from app.scraper.parser import parse
from app.scraper.source_analyzer import classify_source, infer_intent, query_from_url, relevance_for

DIRECTORY_URL = "https://legaldirectory-demo.org/search?q=immigration+lawyers+chicago"


@pytest.fixture
def directory_page(directory_html):
    return parse(directory_html, DIRECTORY_URL)


class TestUrlNormalisation:
    def test_resolves_relative_urls(self):
        assert normalize_url("/contact", "https://acme.com/team") == "https://acme.com/contact"

    def test_strips_tracking_parameters(self):
        url = normalize_url("https://acme.com/?utm_source=x&utm_campaign=y&page=2", "")
        assert "utm_source" not in url and "page=2" in url

    def test_drops_fragments_and_trailing_slash(self):
        assert normalize_url("https://acme.com/about/#team", "") == "https://acme.com/about"

    @pytest.mark.parametrize("href", ["#", "javascript:void(0)", "mailto:a@b.com", "tel:+1234567890"])
    def test_rejects_non_http_hrefs(self, href):
        assert normalize_url(href, "https://acme.com") == ""

    def test_unwraps_search_redirector(self):
        wrapped = "https://www.google.com/url?q=https://acmelaw.com/team&sa=U&ved=xyz"
        assert unwrap_redirect(wrapped) == "https://acmelaw.com/team"

    @pytest.mark.parametrize(
        "url,ok",
        [
            ("https://acme.com/team", True),
            ("https://acme.com/logo.png", False),
            ("https://acme.com/styles.css", False),
            ("https://acme.com/app.js", False),
            ("https://acme.com/brochure.pdf", False),
            ("https://acme.com/cdn-cgi/l/email-protection", False),
        ],
    )
    def test_is_fetchable(self, url, ok):
        assert is_fetchable(url) is ok


class TestLinkClassification:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://acme.com/contact", LinkType.CONTACT),
            ("https://acme.com/contact-us", LinkType.CONTACT),
            ("https://acme.com/our-team", LinkType.TEAM),
            ("https://acme.com/attorneys", LinkType.TEAM),
            ("https://acme.com/about-us", LinkType.ABOUT),
            ("https://acme.com/locations", LinkType.LOCATIONS),
            ("https://acme.com/login", LinkType.IRRELEVANT),
            ("https://acme.com/privacy", LinkType.IRRELEVANT),
            ("https://acme.com/careers", LinkType.IRRELEVANT),
            ("https://www.linkedin.com/company/acme", LinkType.SOCIAL),
        ],
    )
    def test_classification(self, url, expected):
        assert classify_link(url, "", same_domain=True) is expected

    def test_contact_and_team_outrank_generic_pages(self):
        contact, _ = score_link("https://acme.com/contact", "Contact Us", same_domain=True)
        team, _ = score_link("https://acme.com/our-team", "Our Team", same_domain=True)
        generic, _ = score_link("https://acme.com/blog/post-1", "A blog post", same_domain=True)
        login, _ = score_link("https://acme.com/login", "Sign in", same_domain=True)
        assert contact > generic > login
        assert team > generic

    def test_intent_keywords_raise_the_score(self):
        with_intent, reasons = score_link(
            "https://acme.com/immigration", "Immigration Lawyers Chicago",
            intent_keywords=("immigration", "chicago"), same_domain=False,
        )
        without, _ = score_link("https://acme.com/immigration", "Immigration Lawyers Chicago", same_domain=False)
        assert with_intent > without
        assert "intent_match" in reasons


class TestCompanyDomainFiltering:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://acmelaw.com/", True),
            ("https://www.linkedin.com/in/someone", False),
            ("https://www.google.com/search?q=x", False),
            ("https://facebook.com/acme", False),
            ("https://en.wikipedia.org/wiki/Law", False),
        ],
    )
    def test_is_company_candidate(self, url, expected):
        assert is_company_candidate(url) is expected


class TestDirectoryDiscovery:
    def test_finds_the_listed_company_websites(self, directory_page):
        candidates = build_candidates(directory_page.links(), DIRECTORY_URL)
        domains = {c.domain for c in candidates if c.is_external and is_company_candidate(c.url)}
        assert "chicagoimmigration-law.com" in domains
        assert "rivera-immigration.net" in domains
        assert "northshorevisa.co.uk" in domains
        assert "lakesidelaw.com" in domains

    def test_social_and_asset_links_excluded_from_company_domains(self, directory_page):
        candidates = build_candidates(directory_page.links(), DIRECTORY_URL)
        domains = {c.domain for c in candidates if c.is_external and is_company_candidate(c.url)}
        assert "twitter.com" not in domains
        assert "facebook.com" not in domains

    def test_url_variants_collapse_to_one_domain(self, directory_page):
        candidates = build_candidates(directory_page.links(), DIRECTORY_URL)
        matching = [c for c in candidates if c.domain == "chicagoimmigration-law.com"]
        assert matching, "expected the firm's website to be discovered"
        assert all(c.domain == "chicagoimmigration-law.com" for c in matching)


class TestSourceClassification:
    def test_directory_page_is_recognised(self, directory_page):
        analysis = classify_source(DIRECTORY_URL, directory_page)
        assert analysis.source_type in (SourceType.DIRECTORY, SourceType.COMPANY_LISTING)

    def test_company_website_is_recognised(self, home_html):
        url = "https://www.chicagoimmigration-law.com/"
        page = parse(home_html, url)
        assert classify_source(url, page).source_type is SourceType.COMPANY_WEBSITE

    def test_google_url_is_recognised_as_search_results(self):
        analysis = classify_source("https://www.google.com/search?q=immigration+lawyers+chicago", None)
        assert analysis.source_type is SourceType.SEARCH_RESULTS
        assert analysis.is_search_engine


class TestIntentInference:
    def test_reads_the_query_from_a_google_url(self):
        url = "https://www.google.com/search?q=immigration+lawyers+in+chicago"
        assert query_from_url(url) == "immigration lawyers in chicago"

    def test_infers_industry_and_location(self):
        intent = infer_intent("https://www.google.com/search?q=immigration+lawyers+chicago", None)
        assert intent.industry == "legal"
        assert intent.city == "chicago"
        assert "immigration" in intent.keywords

    def test_infers_from_page_when_url_has_no_query(self, directory_page):
        intent = infer_intent("https://legaldirectory-demo.org/browse", directory_page)
        assert intent.industry == "legal"
        assert intent.city == "chicago"

    def test_never_invents_intent(self):
        html = "<html><head><title>Welcome</title></head><body><p>Hello there friend</p></body></html>"
        intent = infer_intent("https://acme.com/", parse(html, "https://acme.com/"))
        assert intent.industry == ""
        assert intent.location == ""

    def test_relevance_prefers_matching_companies(self):
        intent = infer_intent("https://www.google.com/search?q=immigration+lawyers+chicago", None)
        relevant, _ = relevance_for(
            intent, company_name="Chicago Immigration Law Group",
            domain="chicagoimmigration-law.com", text="immigration attorneys in chicago",
        )
        irrelevant, _ = relevance_for(
            intent, company_name="Bright Spark Marketing Agency",
            domain="brightspark-marketing.io", text="we do social media advertising",
        )
        assert relevant > irrelevant

    def test_neutral_when_no_intent_available(self):
        from app.scraper.source_analyzer import SearchIntent

        score, reasons = relevance_for(SearchIntent(), company_name="Anything", domain="anything.com")
        assert score == 50 and "no_intent_inferred" in reasons
