"""PHASE 8 - the admin dashboard's read-only views.

The dashboard is a window onto stored rows, so the guarantees under test are
about faithfulness rather than crawling:

* the numbers are the database's numbers, not a recomputation that could drift;
* a card exists for a domain only when that domain actually produced addresses;
* filters narrow and never widen - an unknown job id returns nothing, not
  everything;
* the endpoints never write.
"""

from __future__ import annotations

import pytest

from app.constants import EmailType, JobStatus


def _seed(job_id: str = "admin-test-job", leads: list[dict] | None = None) -> None:
    """Insert one completed job and its leads directly."""
    from app.db.session import SessionLocal
    from app.models.job import DiscoveredDomain, LeadJob
    from app.models.lead import Lead

    session = SessionLocal()
    try:
        job = LeadJob(
            job_id=job_id,
            source_url="https://directory-demo.org/accounting",
            input_kind="SEARCH_QUERY",
            input_value="Accounting firms in New York City",
            search_query="Accounting firms in New York City",
            status=JobStatus.COMPLETED.value,
            stage="DONE",
            settings_snapshot={},
            search_intent={"industry": "accounting", "city": "new york city"},
            failure_breakdown={},
            notes=[],
            pages_crawled=40,
            emails_found=9,
            domains_crawled=2,
        )
        session.add(job)
        session.flush()

        session.add(DiscoveredDomain(
            job_id=job.id, domain="alpha-demo.com", status="CRAWLED", pages_crawled=7,
        ))

        for entry in (leads or []):
            session.add(Lead(
                job_id=job.id,
                email=entry["email"],
                email_type=entry.get("email_type", EmailType.PERSONAL_BUSINESS.value),
                full_name=entry.get("full_name", ""),
                company_name=entry.get("company_name", ""),
                company_domain=entry["company_domain"],
                industry=entry.get("industry", "accounting"),
                source_name=entry.get("source_name", "Demo Directory"),
                lead_score=entry.get("lead_score", 70),
                phone=entry.get("phone", ""),
                area_match=entry.get("area_match", "UNKNOWN"),
            ))
        session.commit()
    finally:
        session.close()


LEADS = [
    {"email": "ann@alpha-demo.com", "full_name": "Ann Alpha", "company_domain": "alpha-demo.com",
     "company_name": "Alpha Accounting", "lead_score": 90, "phone": "+1 212 555 0100",
     "area_match": "IN_AREA"},
    {"email": "bob@alpha-demo.com", "full_name": "Bob Beta", "company_domain": "alpha-demo.com",
     "company_name": "Alpha Accounting", "lead_score": 80, "area_match": "IN_AREA"},
    {"email": "info@alpha-demo.com", "company_domain": "alpha-demo.com",
     "company_name": "Alpha Accounting", "email_type": EmailType.ROLE.value, "lead_score": 40},
    {"email": "cara@beta-demo.com", "full_name": "Cara Gamma", "company_domain": "beta-demo.com",
     "company_name": "Beta Bookkeeping", "lead_score": 60, "industry": "accounting",
     "area_match": "OUT_OF_AREA"},
    {"email": "dan@gamma-demo.com", "full_name": "Dan Delta", "company_domain": "gamma-demo.com",
     "company_name": "Gamma Legal", "industry": "legal", "lead_score": 50},
]


class TestSystemStats:
    def test_totals_match_the_stored_rows(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/stats").json()

        assert body["leads"]["total"] == 5
        assert body["leads"]["unique_emails"] == 5
        assert body["leads"]["companies"] == 3
        assert body["leads"]["named_contacts"] == 4       # info@ has no person
        assert body["leads"]["role_emails"] == 1
        assert body["leads"]["with_phone"] == 1
        assert body["jobs"]["total"] == 1
        assert body["jobs"]["by_status"]["COMPLETED"] == 1

    def test_crawl_counters_come_from_the_job(self, api_client):
        _seed(leads=LEADS)
        crawl = api_client.get("/api/leadgen/admin/stats").json()["crawl"]
        assert crawl["pages_crawled"] == 40
        assert crawl["emails_found"] == 9
        assert crawl["domains_discovered"] == 1           # one DiscoveredDomain row

    def test_breakdowns_are_ordered_and_labelled(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/stats").json()
        verticals = {row["name"]: row["leads"] for row in body["verticals"]}
        assert verticals == {"accounting": 4, "legal": 1}
        assert body["verticals"][0]["name"] == "accounting", "largest first"
        assert body["geography"] == {"in_area": 2, "out_of_area": 1, "unknown": 2}

    def test_an_empty_system_answers_with_zeroes(self, api_client):
        body = api_client.get("/api/leadgen/admin/stats").json()
        assert body["leads"]["total"] == 0
        assert body["leads"]["average_score"] == 0.0
        assert body["verticals"] == []


class TestDomainCards:
    def test_one_card_per_domain_with_its_addresses(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/domains").json()

        assert body["total"] == 3
        alpha = next(c for c in body["domains"] if c["domain"] == "alpha-demo.com")
        assert alpha["company_name"] == "Alpha Accounting"
        assert alpha["unique_emails"] == 3
        assert alpha["named_contacts"] == 2
        assert alpha["role_emails"] == 1
        assert alpha["pages_crawled"] == 7
        assert {e["email"] for e in alpha["emails"]} == {
            "ann@alpha-demo.com", "bob@alpha-demo.com", "info@alpha-demo.com"}

    def test_cards_are_sorted_by_address_count_by_default(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/domains").json()
        assert body["domains"][0]["domain"] == "alpha-demo.com"

    def test_a_domain_with_no_addresses_is_not_a_card(self, api_client):
        """A card implies harvested addresses; an empty one would be a lie."""
        _seed(leads=[])
        body = api_client.get("/api/leadgen/admin/domains").json()
        assert body["total"] == 0
        assert body["domains"] == []

    @pytest.mark.parametrize("sort", ["leads", "recent", "domain", "score"])
    def test_every_documented_sort_is_accepted(self, api_client, sort):
        _seed(leads=LEADS)
        response = api_client.get(f"/api/leadgen/admin/domains?sort={sort}")
        assert response.status_code == 200
        assert len(response.json()["domains"]) == 3

    def test_an_unknown_sort_is_refused(self, api_client):
        response = api_client.get("/api/leadgen/admin/domains?sort=; DROP TABLE leads")
        assert response.status_code == 400

    def test_search_narrows_by_domain_company_or_address(self, api_client):
        _seed(leads=LEADS)
        for needle in ("alpha-demo", "Alpha Accounting", "ann@alpha"):
            body = api_client.get(f"/api/leadgen/admin/domains?search={needle}").json()
            assert [c["domain"] for c in body["domains"]] == ["alpha-demo.com"], needle

    def test_industry_filter_narrows(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/domains?industry=legal").json()
        assert [c["domain"] for c in body["domains"]] == ["gamma-demo.com"]

    def test_an_unknown_job_filter_returns_nothing_not_everything(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/domains?job_id=does-not-exist").json()
        assert body["total"] == 0

    def test_paging_is_bounded(self, api_client):
        _seed(leads=LEADS)
        first = api_client.get("/api/leadgen/admin/domains?limit=2&offset=0").json()
        second = api_client.get("/api/leadgen/admin/domains?limit=2&offset=2").json()
        assert len(first["domains"]) == 2
        assert len(second["domains"]) == 1
        assert first["total"] == second["total"] == 3
        overlap = {c["domain"] for c in first["domains"]} & {c["domain"] for c in second["domains"]}
        assert not overlap

        assert api_client.get("/api/leadgen/admin/domains?limit=9999").status_code == 422

    def test_the_email_preview_is_capped_and_reports_the_remainder(self, api_client):
        from app.services.admin_service import CARD_EMAIL_LIMIT

        many = [
            {"email": f"person{n}@big-demo.com", "company_domain": "big-demo.com",
             "company_name": "Big Firm", "full_name": f"Person {n}"}
            for n in range(CARD_EMAIL_LIMIT + 5)
        ]
        _seed(leads=many)
        card = api_client.get("/api/leadgen/admin/domains").json()["domains"][0]
        assert card["unique_emails"] == CARD_EMAIL_LIMIT + 5
        assert len(card["emails"]) == CARD_EMAIL_LIMIT, "the card shows a preview, not everything"


class TestTheDashboardOnlyReads:
    def test_reading_the_dashboard_starts_no_job(self, api_client):
        _seed(leads=LEADS)
        before = len(api_client.get("/api/leadgen/jobs").json())
        api_client.get("/api/leadgen/admin/stats")
        api_client.get("/api/leadgen/admin/domains")
        api_client.get("/api/leadgen/admin/industries")
        assert len(api_client.get("/api/leadgen/jobs").json()) == before

    def test_industries_lists_only_what_has_leads(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/industries").json()
        assert body["industries"] == ["accounting", "legal"]


# ---------------------------------------------------------------------------
# Headfield divisions
# ---------------------------------------------------------------------------

class TestDivisionClassification:
    """Attribution reads the run's query first, then the source, then industry.

    Three divisions are live. The accounting sub-lines fold into Accounting, so
    nothing a run produced is left without a home while their own cards wait.
    """

    def test_the_query_decides_even_when_the_source_says_otherwise(self):
        """The measured case that makes query-first necessary.

        A general accounting run scans every accounting directory, so its leads
        carry forensic and bookkeeping source names. The work was done for
        Accounting, and that is the division it must count towards.
        """
        from app.services.divisions import classify

        assert classify(
            query="Accounting firms in New York City",
            source_name="The Manifest - Forensic Accounting",
            industry="accounting",
        ) == "accounting"

    @pytest.mark.parametrize(
        "query, expected",
        [
            ("Accounting firms in Seattle", "accounting"),
            ("CPA firms in Boston", "accounting"),
            ("Bookkeeping firms in Chicago", "accounting"),
            ("Tax preparation firms in Los Angeles", "accounting"),
            ("Forensic accounting firms in Houston", "accounting"),
            ("Outsourced accounting firms in New York City", "accounting"),
            ("Virtual accounting firms in Leeds", "accounting"),
            ("RPO companies in New York City", "rpo"),
            ("Staffing agencies in Vancouver", "rpo"),
            ("recruitment agencies in Toronto", "rpo"),
            ("Executive search firms in Dallas", "rpo"),
            ("Law firms in New York City", "lpo"),
            ("Legal process outsourcing in Pune", "lpo"),
        ],
    )
    def test_queries_land_on_the_right_division(self, query, expected):
        from app.services.divisions import classify

        assert classify(query=query) == expected

    def test_the_accounting_sub_lines_fold_into_accounting(self):
        """Until they get their own cards, their leads must not be orphaned."""
        from app.services.divisions import classify

        for query in ("outsourced accounting firms", "forensic accounting firms",
                      "bookkeeping firms", "tax preparation firms"):
            assert classify(query=query) == "accounting", query

    def test_a_direct_url_run_falls_back_to_the_source(self):
        from app.services.divisions import classify

        assert classify(query="", source_name="Clutch - Staffing") == "rpo"
        assert classify(query="", source_name="The Manifest - Bookkeeping") == "accounting"
        assert classify(query="", source_name="Chambers Associate") == "lpo"

    def test_industry_is_the_last_resort(self):
        from app.services.divisions import classify

        assert classify(query="", source_name="", industry="recruitment") == "rpo"
        assert classify(query="", source_name="", industry="legal") == "lpo"
        assert classify(query="", source_name="", industry="accounting") == "accounting"

    def test_nothing_recognisable_is_unclassified(self):
        from app.services.divisions import classify, UNCLASSIFIED

        assert classify(query="widget makers in Hull") == UNCLASSIFIED
        assert classify() == UNCLASSIFIED


class TestDivisionCards:
    def test_exactly_the_live_divisions_are_carded(self, api_client):
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/divisions").json()
        keys = [card["key"] for card in body["divisions"]]
        assert keys[:3] == ["accounting", "rpo", "lpo"]

    def test_a_division_with_no_work_still_gets_a_card(self, api_client):
        """Zero is a real answer: it says nothing has been done there yet."""
        _seed(leads=[
            {"email": "ann@alpha-demo.com", "company_domain": "alpha-demo.com",
             "company_name": "Alpha Accounting"},
        ])
        body = api_client.get("/api/leadgen/admin/divisions").json()
        rpo = next(c for c in body["divisions"] if c["key"] == "rpo")
        assert rpo["emails"] == 0
        assert rpo["runs"] == 0
        assert rpo["recent_emails"] == []

    def test_counts_land_on_the_division_the_run_was_for(self, api_client):
        # The seeded job's query is "Accounting firms in New York City", so
        # every one of its leads belongs to Accounting - including the one
        # whose industry says legal.
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/divisions").json()
        accounting = next(c for c in body["divisions"] if c["key"] == "accounting")

        assert accounting["emails"] == 5
        assert accounting["unique_emails"] == 5
        assert accounting["companies"] == 3
        assert accounting["named_contacts"] == 4
        assert accounting["runs"] == 1
        assert len(accounting["recent_emails"]) > 0

    def test_the_totals_account_for_every_stored_lead(self, api_client):
        """Nothing may be dropped on the floor by classification."""
        _seed(leads=LEADS)
        body = api_client.get("/api/leadgen/admin/divisions").json()
        assert body["total_emails"] == 5
        assert sum(c["emails"] for c in body["divisions"]) == 5

    def test_unclassified_work_is_shown_not_hidden(self, api_client):
        _seed(job_id="odd-job", leads=[
            {"email": "x@widget-demo.com", "company_domain": "widget-demo.com",
             "industry": "manufacturing", "source_name": ""},
        ])
        from app.db.session import SessionLocal
        from app.models.job import LeadJob

        session = SessionLocal()
        try:
            job = session.query(LeadJob).filter(LeadJob.job_id == "odd-job").one()
            job.search_query = "widget makers in Hull"
            session.commit()
        finally:
            session.close()

        body = api_client.get("/api/leadgen/admin/divisions").json()
        assert sum(c["emails"] for c in body["divisions"]) == 1
        assert any(c["key"] == "unclassified" and c["emails"] == 1 for c in body["divisions"])
