"""PHASE 3 - directory profile resolution.

The gap this closes: a directory that links each business to its own profile
page exposes almost no external domains to link-based discovery. Chambers
Associate's "New York's top law firms" links ~60 firm profiles and 2 external
company domains, so the crawler used to see two prospects on a page of sixty.

    listing -> internal profile -> external company website -> crawl

Fixtures below mirror the real Chambers markup measured on 2026-08-14: a
listing of root-level profile slugs, and profile pages whose firm website is
labelled "Learn more about the firm" and sits alongside careers microsites,
social links, an ATS "Apply here" link and the directory's own contact block.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.discovery.models import BusinessCandidate, SourceType, merge_by_domain
from app.discovery.url_classifier import UrlKind, classify_url, is_profile_url
from app.scraper.parser import parse
from app.scrapers.directory import DirectoryScraper
from app.scrapers.profile_resolver import (
    ProfileResolver,
    apply_to_candidate,
    select_company_website,
)

DIRECTORY = "https://legaldirectory-demo.org"

LISTING_HTML = f"""<html><head><title>New York's top law firms</title></head><body>
<nav><a href="/">Home</a><a href="/contact">Contact</a><a href="/privacy">Privacy</a></nav>
<h1>New York's top law firms</h1>
<p>The leading firms practising in New York, reviewed by associates.</p>
<ul>
  <li><a href="/king-spalding/true-picture/3635/1">King &amp; Spalding</a></li>
  <li><a href="/latham-watkins/true-picture/3689/1">Latham &amp; Watkins</a></li>
  <li><a href="/organisation/law-firms/jones-day">Jones Day</a></li>
  <li><a href="/axinn/true-picture/64283/1">Axinn</a></li>
</ul>
<a href="/law-firms/bostons-top-law-firms">Boston</a>
<a href="/law-firms/law-firm-salaries">Law firm salaries</a>
<footer><a href="https://www.facebook.com/thedirectory">Share</a></footer>
</body></html>"""

# The firm's site is labelled; a careers microsite and the directory's own
# editorial contact sit alongside it.
PROFILE_KS = """<html><head><title>King &amp; Spalding LLP - The Inside View</title></head><body>
<h1>King &amp; Spalding LLP - The Inside View</h1>
<p>King &amp; Spalding is an international firm headquartered in Atlanta.</p>
<a href="http://www.kslaw.com/">Learn more about the firm</a>
<a href="https://www.kslaw.com/pages/careers">Careers at K&amp;S</a>
<a href="https://www.linkedin.com/company/king-and-spalding">LinkedIn</a>
<a href="mailto:hello@kslaw.com">hello@kslaw.com</a>
<footer>
  <p>165 Fleet Street, London EC4A 2AE +442077782025 cait.evans@thedirectory.example</p>
  <a href="https://ceros.com">Site by Ceros</a>
</footer>
</body></html>"""

# Main site linked once without a label; careers microsite linked three times.
PROFILE_LW = """<html><head><title>Latham &amp; Watkins LLP - The Inside View</title></head><body>
<h1>Latham &amp; Watkins LLP - The Inside View</h1>
<p>Latham &amp; Watkins is a global firm with a large New York office.</p>
<a href="https://www.lw.com/">Explore how the firm invests in its associates</a>
<a href="https://www.lwcareers.com/">Careers at Latham</a>
<a href="https://www.lwcareers.com/ambassadors">Connect with a Latham ambassador</a>
<a href="https://www.lwcareers.com/apply">Apply</a>
<footer><p>cait.evans@thedirectory.example</p></footer>
</body></html>"""

# A genuine stub: nothing to extract.
PROFILE_JONES = """<html><head><title>jones-day</title></head><body>
<h1>jones-day</h1>
<p>This firm has not published a profile with us yet, so there is nothing here.</p>
<footer><p>cait.evans@thedirectory.example</p></footer>
</body></html>"""

# Only external link is an applicant tracking system.
PROFILE_AXINN = """<html><head><title>Axinn - The Inside View</title></head><body>
<h1>Axinn - The Inside View</h1>
<p>Axinn is an antitrust and intellectual property boutique.</p>
<a href="https://lawcruit.micronapps.com/sup/lc_supp_app_frm.aspx?id=0&lawfirm=183">Apply here</a>
<footer><p>cait.evans@thedirectory.example</p></footer>
</body></html>"""

FIRM_TEAM = """<html><head><title>Our people</title></head><body>
<h1>Our lawyers</h1>
<div class="person"><h3>John Smith</h3><p>Managing Partner</p>
  <a href="mailto:john.smith@kslaw.com">john.smith@kslaw.com</a></div>
<div class="person"><h3>Jane Doe</h3><p>Partner</p>
  <a href="mailto:jane.doe@kslaw.com">jane.doe@kslaw.com</a></div>
<div class="person"><h3>Robert Brown</h3><p>Associate</p>
  <a href="mailto:robert.brown@kslaw.com">robert.brown@kslaw.com</a></div>
</body></html>"""


def _mock_directory() -> None:
    respx.get(f"{DIRECTORY}/king-spalding/true-picture/3635/1").mock(
        return_value=httpx.Response(200, html=PROFILE_KS))
    respx.get(f"{DIRECTORY}/latham-watkins/true-picture/3689/1").mock(
        return_value=httpx.Response(200, html=PROFILE_LW))
    respx.get(f"{DIRECTORY}/organisation/law-firms/jones-day").mock(
        return_value=httpx.Response(200, html=PROFILE_JONES))
    respx.get(f"{DIRECTORY}/axinn/true-picture/64283/1").mock(
        return_value=httpx.Response(200, html=PROFILE_AXINN))
    respx.get(url__startswith=DIRECTORY).mock(
        return_value=httpx.Response(200, html=LISTING_HTML))


# ---------------------------------------------------------------------------
# Section 2 - URL classification
# ---------------------------------------------------------------------------

class TestUrlClassification:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://d.example/king-spalding/true-picture/3635/1", UrlKind.DIRECTORY_PROFILE),
            ("https://d.example/organisation/law-firms/jones-day", UrlKind.DIRECTORY_PROFILE),
            ("https://d.example/firms/acme-legal", UrlKind.DIRECTORY_PROFILE),
            ("https://d.example/biz/acme-legal", UrlKind.DIRECTORY_PROFILE),
            ("https://d.example/law-firms/new-yorks-top-law-firms", UrlKind.DIRECTORY_LISTING),
            ("https://d.example/law-firms/a-to-z-firm-list", UrlKind.DIRECTORY_LISTING),
            ("https://d.example/law-firms", UrlKind.DIRECTORY_LISTING),
            ("https://d.example/privacy", UrlKind.IRRELEVANT),
            ("https://www.linkedin.com/company/acme", UrlKind.SOCIAL_PROFILE),
            ("https://acmelaw.com/", UrlKind.COMPANY_WEBSITE),
        ],
    )
    def test_classification(self, url, expected):
        assert classify_url(url, source_domain="d.example") is expected

    def test_an_internal_profile_is_never_a_company_website(self):
        url = "https://d.example/king-spalding/true-picture/3635/1"
        assert classify_url(url, source_domain="d.example") is UrlKind.DIRECTORY_PROFILE
        # Seen from a *different* directory it is simply an external site.
        assert classify_url(url, source_domain="other.example") is UrlKind.COMPANY_WEBSITE

    def test_editorial_roundups_are_listings_not_profiles(self):
        for slug in ("new-yorks-top-law-firms", "best-firms-for-diversity",
                     "list-of-firms", "firms-by-size"):
            assert not is_profile_url(f"https://d.example/law-firms/{slug}",
                                      source_domain="d.example")


# ---------------------------------------------------------------------------
# Section 3 - external website extraction
# ---------------------------------------------------------------------------

class TestWebsiteSelection:
    def _pick(self, html, url, name):
        return select_company_website(parse(html, url), url, company_name=name)

    def test_a_labelled_link_wins(self):
        website, reasons = self._pick(
            PROFILE_KS, f"{DIRECTORY}/king-spalding/true-picture/3635/1", "King & Spalding")
        assert "kslaw.com" in website
        assert "website_label+root" in reasons

    def test_the_main_site_beats_a_careers_microsite(self):
        """Measured failure: summing link counts picked lwcareers.com over lw.com."""
        website, _ = self._pick(
            PROFILE_LW, f"{DIRECTORY}/latham-watkins/true-picture/3689/1", "Latham & Watkins")
        assert "lw.com" in website
        assert "lwcareers" not in website

    def test_an_ats_link_is_not_a_company_website(self):
        website, reasons = self._pick(
            PROFILE_AXINN, f"{DIRECTORY}/axinn/true-picture/64283/1", "Axinn")
        assert website == ""
        assert reasons == ["no_external_website_on_profile"]

    def test_a_stub_profile_resolves_to_nothing(self):
        website, reasons = self._pick(
            PROFILE_JONES, f"{DIRECTORY}/organisation/law-firms/jones-day", "Jones Day")
        assert website == ""
        assert "no_external_website_on_profile" in reasons

    def test_a_footer_vendor_credit_is_not_the_company(self):
        website, _ = self._pick(
            PROFILE_KS, f"{DIRECTORY}/king-spalding/true-picture/3635/1", "King & Spalding")
        assert "ceros" not in website

    def test_the_directorys_own_domain_is_never_returned(self):
        website, _ = self._pick(
            PROFILE_KS, f"{DIRECTORY}/king-spalding/true-picture/3635/1", "King & Spalding")
        assert "legaldirectory-demo.org" not in website

    def test_domains_are_normalised(self):
        """http://www.kslaw.com/ and https://kslaw.com are one domain."""
        from app.scraper.validators import registrable_domain

        for variant in ("https://www.kslaw.com", "https://kslaw.com/",
                        "http://kslaw.com", "https://WWW.KSLAW.COM/pages/x"):
            assert registrable_domain(variant) == "kslaw.com"


# ---------------------------------------------------------------------------
# Section 1 - the resolver
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestProfileResolver:
    async def _resolver(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        return Fetcher(settings_for_tests)

    @respx.mock
    async def test_a_profile_resolves_to_the_firms_domain(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        _mock_directory()
        async with Fetcher(settings_for_tests) as fetcher:
            resolver = ProfileResolver(fetcher, config=settings_for_tests)
            result = await resolver.resolve_profile(
                f"{DIRECTORY}/king-spalding/true-picture/3635/1",
                company_name="King & Spalding",
            )

        assert result.fetched is True
        assert result.resolved is True
        assert result.domain == "kslaw.com"
        assert result.website_url.startswith("http")
        assert result.linkedin_url.endswith("king-and-spalding")

    @respx.mock
    async def test_the_editorial_suffix_is_stripped_from_the_name(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        _mock_directory()
        async with Fetcher(settings_for_tests) as fetcher:
            result = await ProfileResolver(fetcher, config=settings_for_tests).resolve_profile(
                f"{DIRECTORY}/latham-watkins/true-picture/3689/1")

        assert result.company_name == "Latham & Watkins LLP"
        assert "Inside View" not in result.company_name

    @respx.mock
    async def test_an_unresolvable_profile_is_reported_not_guessed(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        _mock_directory()
        async with Fetcher(settings_for_tests) as fetcher:
            result = await ProfileResolver(fetcher, config=settings_for_tests).resolve_profile(
                f"{DIRECTORY}/organisation/law-firms/jones-day", company_name="Jones Day")

        assert result.fetched is True
        assert result.resolved is False
        assert result.domain == ""
        assert result.error == ""

    @respx.mock
    async def test_an_unreachable_profile_does_not_raise(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        respx.get(f"{DIRECTORY}/gone").mock(return_value=httpx.Response(404))
        async with Fetcher(settings_for_tests) as fetcher:
            result = await ProfileResolver(fetcher, config=settings_for_tests).resolve_profile(
                f"{DIRECTORY}/gone")

        assert result.fetched is False
        assert result.resolved is False
        assert result.error == "HTTP_404"

    @respx.mock
    async def test_resolve_many_only_fetches_what_needs_it(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        _mock_directory()
        candidates = [
            BusinessCandidate(company_name="King & Spalding",
                              profile_url=f"{DIRECTORY}/king-spalding/true-picture/3635/1"),
            # Already has a domain: must not be fetched again.
            BusinessCandidate(company_name="Already Known",
                              domain="known.example", website_url="https://known.example"),
        ]
        async with Fetcher(settings_for_tests) as fetcher:
            results = await ProfileResolver(fetcher, config=settings_for_tests).resolve_many(candidates)

        assert len(results) == 1
        assert candidates[0].domain == "kslaw.com"
        assert "profile_resolved" in candidates[0].relevance_reasons
        assert candidates[1].domain == "known.example"

    @respx.mock
    async def test_the_budget_is_respected(self, settings_for_tests):
        from app.scraper.fetcher import Fetcher

        _mock_directory()
        candidates = [
            BusinessCandidate(company_name=f"Firm {i}",
                              profile_url=f"{DIRECTORY}/king-spalding/true-picture/3635/{i}")
            for i in range(10)
        ]
        async with Fetcher(settings_for_tests) as fetcher:
            results = await ProfileResolver(fetcher, config=settings_for_tests).resolve_many(
                candidates, limit=3)

        assert len(results) == 3


# ---------------------------------------------------------------------------
# Listing -> profile candidates
# ---------------------------------------------------------------------------

class TestProfileLinkDiscovery:
    def test_profile_links_become_candidates(self, settings_for_tests):
        page = parse(LISTING_HTML, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")
        found = DirectoryScraper(None, config=settings_for_tests).parse_listing(
            page, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")

        names = {b.company_name for b in found}
        assert "King & Spalding" in names
        assert "Latham & Watkins" in names
        assert "Jones Day" in names

    def test_navigation_and_roundups_are_not_businesses(self, settings_for_tests):
        page = parse(LISTING_HTML, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")
        found = DirectoryScraper(None, config=settings_for_tests).parse_listing(
            page, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")

        names = {b.company_name for b in found}
        for chrome in ("Home", "Contact", "Privacy", "Boston", "Law firm salaries"):
            assert chrome not in names

    def test_candidates_carry_a_profile_url_and_no_domain(self, settings_for_tests):
        page = parse(LISTING_HTML, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")
        found = DirectoryScraper(None, config=settings_for_tests).parse_listing(
            page, f"{DIRECTORY}/law-firms/new-yorks-top-law-firms")

        king = next(b for b in found if b.company_name == "King & Spalding")
        assert king.profile_url.endswith("/king-spalding/true-picture/3635/1")
        assert king.domain == "", "a directory profile URL is not the company's website"


# ---------------------------------------------------------------------------
# Section 8 - deduplication with provenance
# ---------------------------------------------------------------------------

class TestDomainDeduplication:
    def test_the_same_firm_from_three_directories_is_one_domain(self):
        businesses = [
            BusinessCandidate(company_name="Example Law Firm", domain="example.com",
                              source_name="Chambers", source_url="https://chambers.example/a",
                              profile_url="https://chambers.example/a/example-law"),
            BusinessCandidate(company_name="Example Law Firm LLP", domain="example.com",
                              source_name="ABA", source_url="https://aba.example/b",
                              phone="+1 212-555-0100"),
            BusinessCandidate(company_name="Example Law", domain="example.com",
                              source_name="NABE", source_url="https://nabe.example/c"),
        ]
        merged = merge_by_domain(businesses)

        assert len(merged) == 1
        firm = merged[0]
        assert firm.domain == "example.com"
        assert set(firm.source_names) == {"Chambers", "ABA", "NABE"}
        assert firm.phone == "+1 212-555-0100", "gaps fill from later sightings"
        assert any("listed_by_3_sources" in r for r in firm.relevance_reasons)

    def test_corroboration_raises_relevance(self):
        one = merge_by_domain([BusinessCandidate(domain="solo.example", relevance=50,
                                                 source_name="Only")])[0]
        many = merge_by_domain([
            BusinessCandidate(domain="both.example", relevance=50, source_name="A"),
            BusinessCandidate(domain="both.example", relevance=50, source_name="B"),
        ])[0]
        assert many.relevance > one.relevance

    def test_unresolved_listings_are_not_merged_together(self):
        businesses = [
            BusinessCandidate(company_name="A", profile_url="https://d.example/a"),
            BusinessCandidate(company_name="B", profile_url="https://d.example/b"),
        ]
        assert len(merge_by_domain(businesses)) == 2

    def test_applying_a_profile_records_provenance(self):
        from app.scrapers.profile_resolver import ResolvedProfile

        candidate = BusinessCandidate(company_name="Acme",
                                      profile_url="https://d.example/acme",
                                      source_name="Demo Directory", relevance=50)
        apply_to_candidate(candidate, ResolvedProfile(
            profile_url="https://d.example/acme", company_name="Acme LLP",
            website_url="https://acme.example", domain="acme.example",
            phone="+1 555", resolved=True, fetched=True,
        ))
        merged = merge_by_domain([candidate])[0]

        assert merged.domain == "acme.example"
        assert merged.phone == "+1 555"
        assert merged.source_names == ["Demo Directory"]
        assert merged.profile_urls == ["https://d.example/acme"]


# ---------------------------------------------------------------------------
# Regression: name/email misattribution on dense staff directories
# ---------------------------------------------------------------------------

# Measured against a real crawl: a firm's A-Z people page puts several staff in
# one DOM block. The container name was attached to every address in the block,
# so astrella.kaye@ came back as "Charles Adams Global" - a real person's email
# labelled with a different person's name.
DENSE_PEOPLE_HTML = """<html><head><title>Our people</title></head><body>
<h1>Our people</h1>
<div class="people">
  <p>Charles Adams Global Head of Corporate
     <a href="mailto:charles.adams@firm-demo.com">charles.adams@firm-demo.com</a></p>
  <p>Astrella Kaye Partner
     <a href="mailto:astrella.kaye@firm-demo.com">astrella.kaye@firm-demo.com</a></p>
  <p>Ghulam Abbas Payroll Manager
     <a href="mailto:ghulam.abbas@firm-demo.com">ghulam.abbas@firm-demo.com</a></p>
</div>
</body></html>"""


class TestNameEmailAttribution:
    def _leads(self):
        from app.scraper.extractor import extract_page

        url = "https://firm-demo.com/people"
        return {
            hit.email: person
            for hit, person in _pair(extract_page(parse(DENSE_PEOPLE_HTML, url), url))
        }

    def test_a_name_is_never_attached_to_someone_elses_address(self):
        people = self._leads()
        for email, name in people.items():
            if not name:
                continue
            local = email.split("@")[0].replace(".", " ").lower()
            first = local.split()[0]
            assert first in name.lower(), (
                f"{email} was labelled {name!r} - that is a different person"
            )

    def test_the_local_part_wins_over_a_shared_container(self):
        people = self._leads()
        assert people["astrella.kaye@firm-demo.com"].lower().startswith("astrella")
        assert people["ghulam.abbas@firm-demo.com"].lower().startswith("ghulam")

    def test_job_titles_do_not_bleed_into_names(self):
        for name in self._leads().values():
            for word in ("global", "payroll", "partner", "manager", "head"):
                assert word not in name.lower(), f"{name!r} contains title text"


def _pair(extraction):
    """(EmailHit, resolved name) for every email on the page."""
    by_email = {p.email: p.full_name for p in extraction.people if p.email}
    for hit in extraction.emails:
        yield hit, by_email.get(hit.email, "")
