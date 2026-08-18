"""Regressions found by running the crawler against real websites.

Each case here is a false positive or misread that a live run actually
produced, kept so it cannot come back.
"""

from __future__ import annotations

import pytest

from app.constants import FetchStatus
from app.scraper.extractor import (
    extract_company,
    extract_emails,
    extract_page,
    looks_like_person_name,
)
from app.scraper.fetcher import classify_body
from app.scraper.parser import node_text, parse
from app.scraper.source_analyzer import infer_intent


class TestObfuscationFalsePositives:
    def test_prose_is_not_read_as_an_obfuscated_email(self):
        """'confidence at scale. Below' must not become confidence@scale.below."""
        html = """
        <html><body><p>We deliver confidence at scale. Below you will find our
        partner program details and a summary of the benefits available.</p></body></html>
        """
        page = parse(html, "https://vendor-example-site.com/about")
        emails = {hit.email for hit in extract_emails(page)}
        assert "confidence@scale.below" not in emails
        assert emails == set()

    @pytest.mark.parametrize(
        "text",
        [
            "Reach the team at our office. Contact details follow.",
            "Available at scale. Every client gets support.",
            "Priced at cost. Delivery included.",
        ],
    )
    def test_bare_at_with_plain_full_stops_is_ignored(self, text):
        page = parse(f"<html><body><p>{text}</p></body></html>", "https://x-example-site.com/")
        assert extract_emails(page) == []

    def test_genuine_obfuscation_still_works(self):
        html = "<html><body><p>Write to john [at] realfirm-site.com for details today.</p></body></html>"
        page = parse(html, "https://realfirm-site.com/")
        assert {h.email for h in extract_emails(page)} == {"john@realfirm-site.com"}

    def test_worded_obfuscation_still_works(self):
        html = "<html><body><p>Write to john at realfirm-site dot com for details today.</p></body></html>"
        page = parse(html, "https://realfirm-site.com/")
        assert {h.email for h in extract_emails(page)} == {"john@realfirm-site.com"}

    def test_implausible_tld_is_rejected(self):
        html = "<html><body><p>Sold at auction [dot] tomorrow in the main hall.</p></body></html>"
        page = parse(html, "https://x-example-site.com/")
        assert extract_emails(page) == []


class TestNameFalsePositives:
    @pytest.mark.parametrize(
        "value",
        ["Summary Block", "Summary Block Thi", "Learn More", "Case Study",
         "Press Release", "Board Member", "Our Partners", "Sample Template"],
    )
    def test_cms_furniture_is_not_a_person_name(self, value):
        assert not looks_like_person_name(value)

    def test_node_text_truncates_on_a_word_boundary(self):
        """Mid-word truncation created the bogus name 'Summary Block Thi'."""
        html = "<html><body><div>Summary Block This is a long paragraph of text</div></body></html>"
        node = parse(html, "").css_first("div")
        assert not node_text(node, 20).endswith("Thi")
        assert " " not in node_text(node, 20)[-1:]

    def test_role_email_on_a_squarespace_style_block_gets_no_name(self):
        html = """
        <html><body>
          <div class="sqs-block summary-block">
            <h2>Summary Block</h2>
            <p>This section lists our services and how to reach the agency team.</p>
            <a href="mailto:insurance@agency-example-site.org">insurance@agency-example-site.org</a>
          </div>
        </body></html>
        """
        page = parse(html, "https://agency-example-site.org/")
        for person in extract_page(page, "https://agency-example-site.org/").people:
            assert person.full_name != "Summary Block"
            assert "Block" not in person.full_name


class TestCompanyNameFromTitle:
    def test_tagline_is_not_used_as_the_company_name(self):
        html = (
            "<html><head><title>Court filing integration for modern law firms | InfoTrack</title>"
            "</head><body><p>Filing tools for firms.</p></body></html>"
        )
        page = parse(html, "https://infotrack-example-site.com/")
        assert extract_company(page)["company_name"] == "InfoTrack"

    def test_og_site_name_wins(self):
        html = (
            "<html><head><title>Contact Us | Some Very Long Marketing Tagline Here</title>"
            "<meta property='og:site_name' content='Acme Legal Group'></head>"
            "<body><p>Hello</p></body></html>"
        )
        page = parse(html, "https://acme-example-site.com/")
        assert extract_company(page)["company_name"] == "Acme Legal Group"

    def test_falls_back_to_the_domain_when_the_title_is_useless(self):
        html = "<html><head><title>A very long descriptive marketing sentence about our services and values</title></head><body><p>Hi</p></body></html>"
        page = parse(html, "https://acmelegal-example-site.com/")
        # The domain is turned into a readable name rather than left as a slug.
        assert extract_company(page)["company_name"] == "Acmelegal Example Site"


class TestBlockDetectionFalsePositives:
    def test_an_article_mentioning_captcha_is_not_flagged_as_blocked(self):
        body = " ".join(
            ["A CAPTCHA is a challenge used to determine whether a user is human."] * 40
        )
        html = f"<html><head><title>CAPTCHA</title></head><body><article>{body}</article></body></html>"
        assert classify_body(html) is FetchStatus.OK

    def test_a_short_captcha_interstitial_is_still_blocked(self):
        html = "<html><body><h1>Access denied</h1><p>Please complete the captcha.</p></body></html>"
        assert classify_body(html) is FetchStatus.BLOCKED

    def test_strong_signal_is_blocked_even_on_a_long_page(self):
        filler = " ".join(["Some ordinary page content here."] * 60)
        html = f"<html><body><p>Checking your browser before accessing the site.</p><p>{filler}</p></body></html>"
        assert classify_body(html) is FetchStatus.BLOCKED


class TestIntentFalsePositives:
    def test_bar_association_is_legal_not_hospitality(self):
        html = (
            "<html><head><title>Chicago Bar Association</title>"
            "<meta name='description' content='The Chicago Bar Association serves lawyers.'>"
            "</head><body><h1>Chicago Bar Association</h1></body></html>"
        )
        intent = infer_intent("https://www.chicagobar-example-site.org/", parse(html, "https://www.chicagobar-example-site.org/"))
        assert intent.industry == "legal"
        assert intent.city == "chicago"


class TestUncorroboratedNameAssociation:
    def test_cms_heading_is_not_attached_to_an_address(self):
        """A live run produced full_name='Featured Aenean' for insurance@."""
        html = """
        <html><body>
          <div class="block">
            <h3>Featured Aenean</h3>
            <p>Aenean commodo ligula eget dolor. Cum sociis natoque penatibus.</p>
            <a href="mailto:insurance@assoc-example-site.org">Email us</a>
          </div>
        </body></html>
        """
        page = parse(html, "https://assoc-example-site.org/")
        for person in extract_page(page, "https://assoc-example-site.org/").people:
            assert person.full_name == "" or "Aenean" not in person.full_name

    def test_a_name_with_a_title_in_the_same_block_is_still_accepted(self):
        html = """
        <html><body>
          <div class="block">
            <h3>Amanda Clarke</h3>
            <p class="role">Chief Operating Officer</p>
            <a href="mailto:aclarke@realfirm-site.com">Email</a>
          </div>
        </body></html>
        """
        page = parse(html, "https://realfirm-site.com/about")
        people = {p.email: p for p in extract_page(page, "https://realfirm-site.com/about").people}
        assert people["aclarke@realfirm-site.com"].full_name == "Amanda Clarke"


class TestDepartmentMailboxes:
    @pytest.mark.parametrize(
        "local",
        ["insurance", "membership", "helpdesk", "customersuccess", "events", "claims"],
    )
    def test_department_mailboxes_classify_as_role(self, local):
        from app.constants import EmailType
        from app.scraper.validators import classify_email_type

        assert classify_email_type(f"{local}@assoc-example-site.org") is EmailType.ROLE

    def test_role_mailboxes_are_kept_not_discarded(self):
        """Role addresses stay in the result set; filtering is the user's choice."""
        html = '<html><body><p>Contact <a href="mailto:membership@assoc-example-site.org">us</a> for details on joining today.</p></body></html>'
        page = parse(html, "https://assoc-example-site.org/")
        assert {h.email for h in extract_emails(page)} == {"membership@assoc-example-site.org"}


class TestCompanyIdentityIsolation:
    async def test_crawled_company_never_inherits_the_directory_name(self, db_session):
        """A partner page echoing 'Chicago Bar Association' must not rename the vendor."""
        import httpx, respx
        from app.config import Settings
        from app.constants import JobStatus
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        directory = (
            "<html><head><title>Chicago Bar Association</title>"
            "<meta property='og:site_name' content='Chicago Bar Association'></head>"
            "<body><h1>Chicago Bar Association</h1>"
            "<p>Member benefits from our partners for Chicago attorneys and law firms.</p>"
            "<div class='listing'><a href='https://vendorsoft-example-site.com/'>Vendor Software</a></div>"
            "</body></html>"
        )
        # The vendor's own landing page is branded for the association.
        vendor = (
            "<html><head><title>Chicago Bar Association | Member Benefit</title>"
            "<meta property='og:site_name' content='Chicago Bar Association'></head>"
            "<body><h1>Exclusive offer</h1>"
            "<p>Questions? Email <a href='mailto:support@vendorsoft-example-site.com'>support</a> "
            "for help with billing software for law firms.</p></body></html>"
        )

        job = LeadJob(job_id="reg-identity", source_url="https://chicagobar-example-site.org/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
            mock.get("https://chicagobar-example-site.org/").mock(return_value=httpx.Response(200, html=directory))
            mock.get(url__regex=r"https://vendorsoft-example-site\.com/?$").mock(
                return_value=httpx.Response(200, html=vendor))
            mock.route().mock(return_value=httpx.Response(404))
            config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
                              crawl_source_pagination=False)
            await ExtractionPipeline("reg-identity", "https://chicagobar-example-site.org/", config=config).run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="reg-identity").one()
        leads = db_session.query(Lead).filter_by(job_id=stored.id).all()
        vendor_lead = next(l for l in leads if l.company_domain == "vendorsoft-example-site.com")
        assert vendor_lead.company_name != "Chicago Bar Association"
        assert vendor_lead.company_name == "Vendorsoft Example Site"


class TestSourceDomainIsCrawled:
    async def test_pasting_a_company_website_crawls_that_company(self, db_session):
        """Previously a firm's own site was the one site never crawled."""
        import httpx, respx
        from app.config import Settings
        from app.constants import JobStatus
        from app.models.job import DiscoveredDomain, LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        home = (
            "<html><head><title>Acme Immigration Law</title></head><body>"
            "<nav><a href='/our-team'>Our Team</a><a href='/contact'>Contact</a></nav>"
            "<h1>Immigration attorneys in Chicago</h1>"
            "<p>We help families and businesses with visas and green cards.</p>"
            "<a href='https://userway.org'>Accessibility</a>"
            "<a href='https://www.avvo.com/attorneys/acme'>Our Avvo profile</a>"
            "</body></html>"
        )
        team = (
            "<html><head><title>Our Team | Acme Immigration Law</title></head><body>"
            "<h1>Our Team</h1>"
            "<div class='team-member'><h3>Beata Leja</h3><p class='title'>Managing Partner</p>"
            "<a href='mailto:bleja@acme-immigration-site.com'>Email</a></div>"
            "</body></html>"
        )
        job = LeadJob(job_id="reg-source-domain", source_url="https://acme-immigration-site.com/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
            mock.get(url__regex=r"https://acme-immigration-site\.com/?$").mock(
                return_value=httpx.Response(200, html=home))
            mock.get("https://acme-immigration-site.com/our-team").mock(
                return_value=httpx.Response(200, html=team))
            mock.get("https://acme-immigration-site.com/contact").mock(
                return_value=httpx.Response(200, html=home))
            mock.route().mock(return_value=httpx.Response(404))

            config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
                              crawl_source_pagination=False)
            await ExtractionPipeline("reg-source-domain", "https://acme-immigration-site.com/",
                                     config=config).run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="reg-source-domain").one()
        domains = {d.domain for d in db_session.query(DiscoveredDomain).filter_by(job_id=stored.id).all()}
        assert "acme-immigration-site.com" in domains, "the source company must be crawled"

        leads = db_session.query(Lead).filter_by(job_id=stored.id).all()
        beata = next(l for l in leads if l.email == "bleja@acme-immigration-site.com")
        assert beata.full_name == "Beata Leja"
        assert beata.job_title == "Managing Partner"

    async def test_infrastructure_and_aggregator_domains_are_not_crawled(self, db_session):
        from app.scraper.links import is_company_candidate

        for url in (
            "https://userway.org/", "https://www.acuityscheduling.com/",
            "https://www.avvo.com/attorneys/x", "https://www.bestlawyers.com/firms/y",
            "https://www.martindale.com/z", "https://www.yelp.com/biz/q",
        ):
            assert not is_company_candidate(url), f"{url} is not a prospect"


class TestLocalPartNameMatching:
    def test_initial_plus_surname_resolves_against_a_name_on_the_page(self):
        html = """
        <html><body>
          <div class="attorneys">
            <h3>Beata Leja</h3><h3>Grace Parsons</h3><h3>Chandni Shah</h3>
          </div>
          <div class="contacts">
            <p>bleja@firm-example-site.com</p>
            <p>gparsons@firm-example-site.com</p>
          </div>
        </body></html>
        """
        page = parse(html, "https://firm-example-site.com/attorneys")
        people = {p.email: p for p in extract_page(page, "https://firm-example-site.com/attorneys").people}
        assert people["bleja@firm-example-site.com"].full_name == "Beata Leja"
        assert people["gparsons@firm-example-site.com"].full_name == "Grace Parsons"

    def test_ambiguous_local_part_is_left_unnamed(self):
        """Two people could be 'jsmith' - guessing between them would be wrong."""
        html = """
        <html><body>
          <div><h3>John Smith</h3><h3>Jane Smith</h3></div>
          <p>jsmith@firm-example-site.com</p>
        </body></html>
        """
        page = parse(html, "https://firm-example-site.com/team")
        for person in extract_page(page, "https://firm-example-site.com/team").people:
            if person.email == "jsmith@firm-example-site.com":
                assert person.full_name == ""

    def test_local_part_matching_no_name_on_page_stays_empty(self):
        html = "<html><body><p>Write to xqzptr@firm-example-site.com for details on our services.</p></body></html>"
        page = parse(html, "https://firm-example-site.com/")
        for person in extract_page(page, "https://firm-example-site.com/").people:
            assert person.full_name == ""


class TestJunkEmailRejection:
    def test_hash_like_asset_domain_is_rejected(self):
        from app.scraper.validators import is_valid_email

        assert not is_valid_email("chris@2x-d5c7cf5a6faf4a17ee39986eafde206.com")
        assert is_valid_email("chris@realfirm-site.com")

    @pytest.mark.parametrize(
        "value", ["Estates Trusts", "Focus COVID", "Smith Litigation", "Acme Holdings", "Jones Law Group"]
    )
    def test_firm_and_practice_labels_are_not_person_names(self, value):
        assert not looks_like_person_name(value)

    def test_known_limitation_eponymous_firms_are_indistinguishable(self):
        """A firm named after its partners ("Babst Calland") is lexically identical
        to a person's name, so no word list can separate them. We accept it and
        rely on DOM association instead of guessing from text."""
        assert looks_like_person_name("Babst Calland")
