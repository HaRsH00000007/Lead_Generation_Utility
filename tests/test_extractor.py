"""Email, phone, name and person-association extraction."""

from __future__ import annotations

import pytest

from app.constants import EmailType, ExtractionMethod
from app.scraper.extractor import (
    deobfuscate_email,
    derive_name_from_email,
    extract_emails,
    extract_page,
    extract_phones,
    find_title_in_text,
    looks_like_person_name,
    name_matches_email,
    normalize_phone,
    split_name,
)
from app.scraper.parser import parse

TEAM_URL = "https://www.chicagoimmigration-law.com/our-team"


@pytest.fixture
def team_page(team_html):
    return parse(team_html, TEAM_URL)


class TestEmailExtraction:
    def test_finds_emails_from_every_surface(self, team_page):
        found = {hit.email for hit in extract_emails(team_page)}
        assert "john.smith@chicagoimmigration-law.com" in found      # mailto
        assert "maria.garcia@chicagoimmigration-law.com" in found    # obfuscated text
        assert "r.brown@chicagoimmigration-law.com" in found         # data attribute
        assert "priya.patel@chicagoimmigration-law.com" in found     # microdata
        assert "info@chicagoimmigration-law.com" in found            # plain text

    def test_records_the_strongest_extraction_method(self, team_page):
        by_email = {hit.email: hit for hit in extract_emails(team_page)}
        assert by_email["john.smith@chicagoimmigration-law.com"].method is ExtractionMethod.MAILTO
        assert by_email["maria.garcia@chicagoimmigration-law.com"].method is ExtractionMethod.OBFUSCATED_TEXT

    def test_does_not_extract_image_filenames(self, directory_html):
        page = parse(directory_html, "https://legaldirectory-demo.org/search")
        assert not any("2x.png" in hit.email for hit in extract_emails(page))

    def test_ignores_emails_inside_script_tags(self, directory_html):
        page = parse(directory_html, "https://legaldirectory-demo.org/search")
        found = {hit.email for hit in extract_emails(page)}
        assert "analytics@legaldirectory-demo.org" not in found

    def test_classifies_role_vs_personal(self, team_page):
        by_email = {hit.email: hit for hit in extract_emails(team_page)}
        assert by_email["info@chicagoimmigration-law.com"].email_type is EmailType.ROLE
        assert by_email["john.smith@chicagoimmigration-law.com"].email_type is EmailType.PERSONAL_BUSINESS


class TestObfuscation:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("john [at] example-site.com", "john@example-site.com"),
            ("john (at) example-site.com", "john@example-site.com"),
            ("john [at] example-site [dot] com", "john@example-site.com"),
            ("john (at) example-site (dot) com", "john@example-site.com"),
            ("john at example-site dot com", "john@example-site.com"),
        ],
    )
    def test_deobfuscation(self, raw, expected):
        assert deobfuscate_email(raw) == expected

    def test_plain_text_is_untouched(self):
        assert deobfuscate_email("john@example-site.com") == "john@example-site.com"


class TestPhones:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("(312) 555-0142", "(312) 555-0142"),
            ("312-555-0142", "(312) 555-0142"),
            ("312.555.0142", "(312) 555-0142"),
            ("+1 312 555 0142", "+13125550142"),
            ("13125550142", "+1 (312) 555-0142"),
        ],
    )
    def test_normalisation(self, raw, expected):
        assert normalize_phone(raw) == expected

    @pytest.mark.parametrize("raw", ["2024", "123", "00000000000", "", "12345678901234567890"])
    def test_rejects_non_phones(self, raw):
        assert normalize_phone(raw) == ""

    def test_extracts_from_page(self, team_page):
        phones = extract_phones(team_page)
        assert "(312) 555-0142" in phones
        assert "(312) 555-0143" in phones


class TestNames:
    @pytest.mark.parametrize("value", ["John Smith", "Maria Garcia", "Priya Patel", "Mary-Jane O'Brien"])
    def test_accepts_real_names(self, value):
        assert looks_like_person_name(value)

    @pytest.mark.parametrize(
        "value",
        [
            "Senior Associate Attorney",   # a title, not a name
            "Managing Partner",
            "Contact Us",
            "Privacy Policy",
            "Read More",
            "John",                        # single token
            "J S",
            "Suite 2100",
        ],
    )
    def test_rejects_non_names(self, value):
        assert not looks_like_person_name(value)

    def test_split_name_drops_prefix_and_suffix(self):
        assert split_name("Dr. John Smith Jr.") == ("John", "Smith")

    @pytest.mark.parametrize(
        "name,email,expected",
        [
            ("John Smith", "john.smith@acme.com", True),
            ("John Smith", "jsmith@acme.com", True),
            # first-name-only mailboxes are common and count as corroboration
            ("John Smith", "john@acme.com", True),
            ("John Smith", "maria.garcia@acme.com", False),
            ("John Smith", "info@acme.com", False),
        ],
    )
    def test_name_matches_email(self, name, email, expected):
        assert name_matches_email(name, email) is expected

    def test_derive_name_from_email(self):
        assert derive_name_from_email("john.smith@acme.com") == "John Smith"
        assert derive_name_from_email("info@acme.com") == ""

    def test_find_title(self):
        assert "Managing Partner" in find_title_in_text("John Smith Managing Partner")


class TestPersonAssociation:
    def test_associates_each_person_with_their_own_email(self, team_page):
        people = {p.email: p for p in extract_page(team_page, TEAM_URL).people}

        john = people["john.smith@chicagoimmigration-law.com"]
        assert john.full_name == "John Smith"
        assert john.job_title == "Managing Partner"

        maria = people["maria.garcia@chicagoimmigration-law.com"]
        assert maria.full_name == "Maria Garcia"
        assert maria.job_title == "Senior Associate Attorney"

        robert = people["r.brown@chicagoimmigration-law.com"]
        assert robert.full_name == "Robert Brown"
        assert robert.job_title == "Paralegal"

    def test_title_is_not_the_whole_card_text(self, team_page):
        people = {p.email: p for p in extract_page(team_page, TEAM_URL).people}
        john = people["john.smith@chicagoimmigration-law.com"]
        assert "Direct" not in john.job_title
        assert len(john.job_title) < 40

    def test_role_address_is_never_given_a_person(self, team_page):
        extraction = extract_page(team_page, TEAM_URL)
        for person in extraction.people:
            assert person.email != "info@chicagoimmigration-law.com"

    def test_does_not_borrow_an_unrelated_name_from_elsewhere_on_the_page(self):
        """A name far from the email must not be attached to it."""
        html = """
        <html><body>
          <div class="bio"><h3>John Smith</h3><p>Managing Partner</p></div>
          <hr>
          <div class="unrelated"><p>Send questions to enquiries@otherfirm-legal.com</p></div>
        </body></html>
        """
        page = parse(html, "https://otherfirm-legal.com/about")
        for person in extract_page(page, "https://otherfirm-legal.com/about").people:
            assert not (person.email == "enquiries@otherfirm-legal.com" and person.full_name == "John Smith")

    def test_microdata_person_is_extracted(self, team_page):
        people = {p.email: p for p in extract_page(team_page, TEAM_URL).people}
        assert people["priya.patel@chicagoimmigration-law.com"].full_name == "Priya Patel"


class TestPageLevelExtraction:
    def test_company_identity_and_address_from_json_ld(self, team_page):
        extraction = extract_page(team_page, TEAM_URL)
        assert extraction.company_name == "Chicago Immigration Law Group"
        assert extraction.city == "Chicago"
        assert extraction.state == "IL"
        assert extraction.postal_code == "60606"
        assert extraction.industry == "Legal Services"

    def test_page_kind_detection(self, team_page, contact_html):
        assert extract_page(team_page, TEAM_URL).page_kind == "team"
        contact = parse(contact_html, "https://www.chicagoimmigration-law.com/contact")
        assert extract_page(contact, "https://www.chicagoimmigration-law.com/contact").page_kind == "contact"

    def test_social_links_captured_but_share_links_ignored(self, team_page, directory_html):
        assert "linkedin_url" in extract_page(team_page, TEAM_URL).social
        page = parse(directory_html, "https://legaldirectory-demo.org/search")
        assert "facebook_url" not in extract_page(page, "https://legaldirectory-demo.org/search").social
