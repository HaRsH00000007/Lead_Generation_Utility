"""Phase 10 quality fixes, pinned.

Each case here reproduces an audited defect: non-ASCII and ALL-CAPS names
rejected, one page-level phone smeared across every lead, dates read as
phones, substring geography verdicts, and a lead-score bonus that rewarded
the scorer's own bookkeeping. Offline, like every other test.
"""

from __future__ import annotations

import pytest

from app.constants import ExtractionMethod
from app.scraper.deduplicator import deduplicate
from app.scraper.extractor import (
    EmailHit,
    PageExtraction,
    PersonCandidate,
    extract_page,
    extract_phones,
    looks_like_person_name,
    normalize_phone,
)
from app.scraper.normalizer import (
    AREA_UNKNOWN,
    IN_AREA,
    OUT_OF_AREA,
    NormalizedLead,
    build_leads,
    classify_area,
)
from app.scraper.parser import parse
from app.scraper.scorer import score_lead


# ---------------------------------------------------------------------------
# 1. Names: Unicode letters and ALL-CAPS directories
# ---------------------------------------------------------------------------

class TestUnicodeAndAllCapsNames:
    @pytest.mark.parametrize(
        "value",
        ["José García", "Björn Müller", "Nguyễn Văn An", "François Côté",
         "Zoë O'Connor"],
    )
    def test_accented_names_are_accepted(self, value):
        assert looks_like_person_name(value)

    @pytest.mark.parametrize("value", ["JOHN SMITH", "MARIA GARCIA-LOPEZ", "JOSÉ GARCÍA"])
    def test_all_caps_staff_directory_names_are_accepted(self, value):
        assert looks_like_person_name(value)

    @pytest.mark.parametrize(
        "value",
        [
            "CONTACT US",            # stopwords survive the caps fix
            "PRIVACY POLICY",
            "SUMMARY BLOCK",         # CMS furniture
            "FOCUS COVID",           # practice-area label
            "ACME HOLDINGS",         # firm label
            "READ MORE",
        ],
    )
    def test_shouty_non_names_are_still_rejected(self, value):
        assert not looks_like_person_name(value)

    def test_all_caps_card_yields_a_named_person(self):
        """An ALL-CAPS staff directory used to produce zero named leads."""
        html = """
        <html><body>
          <div class="team-member">
            <h3>JOSÉ GARCÍA</h3><p class="title">Managing Partner</p>
            <a href="mailto:jgarcia@realfirm-site.com">Email</a>
          </div>
        </body></html>
        """
        page = parse(html, "https://realfirm-site.com/team")
        people = {p.email: p for p in extract_page(page, "https://realfirm-site.com/team").people}
        assert people["jgarcia@realfirm-site.com"].full_name == "JOSÉ GARCÍA"


# ---------------------------------------------------------------------------
# 2. Page-level phones stay on the page
# ---------------------------------------------------------------------------

def _extraction(emails, phones):
    return PageExtraction(
        url="https://firm-example-site.com/contact",
        emails=[EmailHit(email=e, method=ExtractionMethod.MAILTO) for e in emails],
        phones=list(phones),
    )


class TestPageLevelPhoneAttachment:
    def test_multi_lead_page_does_not_smear_one_phone_over_everybody(self):
        """A directory page's first phone was attached to every firm on it."""
        extraction = _extraction(
            ["a@one-example-site.com", "b@two-example-site.com"], ["(312) 555-0142"]
        )
        leads = build_leads(extraction, source_url=extraction.url)
        assert len(leads) == 2
        assert all(lead.phone == "" for lead in leads)

    def test_single_lead_page_still_gets_the_page_phone(self):
        extraction = _extraction(["a@one-example-site.com"], ["(312) 555-0142"])
        leads = build_leads(extraction, source_url=extraction.url)
        assert leads[0].phone == "(312) 555-0142"

    def test_card_level_phone_survives_on_a_multi_lead_page(self):
        extraction = _extraction(
            ["a@one-example-site.com", "b@two-example-site.com"], ["(312) 555-0142"]
        )
        extraction.people = [
            PersonCandidate(full_name="Ann Alpha", first_name="Ann", last_name="Alpha",
                            email="a@one-example-site.com", phone="(312) 555-0199",
                            confidence=85, association="card"),
        ]
        leads = {lead.email: lead for lead in build_leads(extraction, source_url=extraction.url)}
        assert leads["a@one-example-site.com"].phone == "(312) 555-0199"
        assert leads["b@two-example-site.com"].phone == ""


# ---------------------------------------------------------------------------
# 3. Dates and ZIP+4 are not phone numbers
# ---------------------------------------------------------------------------

class TestDatesAreNotPhones:
    @pytest.mark.parametrize(
        "raw",
        ["2026-08-27", "1999-12-31", "12345-6789", "20260827"],
    )
    def test_date_and_zip_shapes_are_rejected(self, raw):
        assert normalize_phone(raw) == ""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("(312) 555-0142", "(312) 555-0142"),
            ("+44 20 7946 0958", "+442079460958"),
            ("555-0142", "5550142"),                # bare 7-digit local number
        ],
    )
    def test_real_phone_formats_still_normalise(self, raw, expected):
        assert normalize_phone(raw) == expected

    def test_a_page_of_dates_yields_no_phones(self):
        html = """
        <html><body>
          <p>Published: 2026-08-27. Updated 2025-01-02.</p>
          <p>Mail us at Springfield IL 12345-6789.</p>
        </body></html>
        """
        page = parse(html, "https://blog-example-site.com/post")
        assert extract_phones(page) == []


# ---------------------------------------------------------------------------
# 4. Person dedupe: keyed replacement, same behavior
# ---------------------------------------------------------------------------

class TestPersonDedupeIndexing:
    def _lead(self, email, **kwargs):
        data = {
            "email": email,
            "first_name": "John", "last_name": "Smith", "full_name": "John Smith",
            "company_domain": "acme-example-site.com",
        }
        data.update(kwargs)
        return NormalizedLead(**data)

    def test_stronger_address_replaces_the_weaker_in_place(self):
        weak = self._lead("jsmith@acme-example-site.com")
        other = NormalizedLead(email="info@zeta-example-site.com")
        strong = self._lead("john.smith@acme-example-site.com",
                            job_title="Managing Partner", lead_score=80)
        result = deduplicate([weak, other, strong])
        assert result.person_duplicates == 1
        # The winner takes the loser's slot; unrelated leads keep theirs.
        assert [l.email for l in result.leads] == [
            "john.smith@acme-example-site.com", "info@zeta-example-site.com",
        ]
        assert "also:jsmith@acme-example-site.com" in result.leads[0].all_source_urls

    def test_three_addresses_for_one_person_collapse_to_the_best(self):
        leads = [
            self._lead("jsmith@acme-example-site.com"),
            self._lead("john.smith@acme-example-site.com", job_title="Partner", lead_score=70),
            self._lead("js@acme-example-site.com"),
        ]
        result = deduplicate(leads)
        assert len(result.leads) == 1
        assert result.leads[0].email == "john.smith@acme-example-site.com"
        assert result.person_duplicates == 2


# ---------------------------------------------------------------------------
# 5. Geography: token-level verdicts, no substring matching
# ---------------------------------------------------------------------------

class TestClassifyAreaSubstringRegressions:
    def test_a_london_street_named_arlington_is_not_in_arlington(self):
        """'1 Arlington Street, London' used to answer an Arlington search."""
        assert classify_area(
            company_city="", company_state="", company_country="",
            company_address="1 Arlington Street, London",
            search_city="arlington", search_state="", search_country="",
        ) == OUT_OF_AREA

    def test_washington_pa_is_not_washington_dc(self):
        assert classify_area(
            company_city="Washington", company_state="PA", company_country="US",
            search_city="washington", search_state="", search_country="",
        ) == OUT_OF_AREA

    def test_a_metro_member_across_a_state_line_is_still_in_area(self):
        """Newark, NJ answers a New York City search; the metro crosses states."""
        assert classify_area(
            company_city="Newark", company_state="NJ", company_country="US",
            search_city="new york city", search_state="", search_country="",
        ) == IN_AREA

    def test_iso_country_codes_compare_like_country_names(self):
        assert classify_area(
            company_city="Harrow", company_state="", company_country="GB",
            search_city="new york city", search_state="", search_country="US",
        ) == OUT_OF_AREA

    def test_matching_country_answers_a_country_only_search(self):
        assert classify_area(
            company_city="", company_state="", company_country="US",
            search_city="", search_state="", search_country="United States",
        ) == IN_AREA

    def test_no_published_location_is_still_unknown_never_dropped(self):
        """The documented contract: UNKNOWN means 'nothing published'."""
        assert classify_area(
            company_city="", company_state="", company_country="",
            company_address="",
            search_city="arlington", search_state="", search_country="",
        ) == AREA_UNKNOWN

    def test_a_full_state_name_from_the_full_table_matches(self):
        """The old 13-entry abbreviation map missed most states."""
        assert classify_area(
            company_city="", company_state="Ohio", company_country="",
            search_city="", search_state="OH", search_country="",
        ) == IN_AREA


# ---------------------------------------------------------------------------
# 6. company_domain score bonus needs independent corroboration
# ---------------------------------------------------------------------------

class TestCompanyDomainBonusCorroboration:
    def _lead(self, **kwargs):
        data = {
            "email": "ann@acme-example-site.com",
            "company_domain": "acme-example-site.com",
            "website": "https://acme-example-site.com",
        }
        data.update(kwargs)
        return NormalizedLead(**data)

    def test_directory_lead_with_mirrored_domain_gets_no_bonus(self):
        """company_domain was set FROM the email - matching it proves nothing."""
        lead = self._lead(contact_page_url="https://somedirectory-example.org/listing/acme")
        _, reasons = score_lead(lead)
        assert "company_domain" not in reasons

    def test_email_found_on_its_own_domain_earns_the_bonus(self):
        lead = self._lead(contact_page_url="https://acme-example-site.com/contact")
        score_with, reasons = score_lead(lead)
        assert "company_domain" in reasons
        mirrored = self._lead(contact_page_url="https://somedirectory-example.org/listing/acme")
        score_without, _ = score_lead(mirrored)
        assert score_with > score_without

    def test_no_website_evidence_means_no_bonus(self):
        lead = self._lead(website="", contact_page_url="")
        _, reasons = score_lead(lead)
        assert "company_domain" not in reasons
