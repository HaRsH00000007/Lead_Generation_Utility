"""API contract, job lifecycle over HTTP, filtering and export."""

from __future__ import annotations

import csv
import io
import json

import pytest

from app.constants import EmailType


@pytest.fixture
def seeded_job(api_client):
    """A completed job with a handful of representative leads."""
    from app.db.session import SessionLocal
    from app.models.job import DiscoveredDomain, LeadJob
    from app.models.lead import Lead

    session = SessionLocal()
    job = LeadJob(
        job_id="seeded-1",
        source_url="https://legaldirectory-demo.org/search?q=immigration+lawyers+chicago",
        source_domain="legaldirectory-demo.org",
        source_type="DIRECTORY",
        status="COMPLETED",
        stage="DONE",
        progress=100,
        raw_links_found=120, unique_urls=90, unique_domains=40, relevant_domains=28,
        domains_queued=28, domains_crawled=22, domains_failed=4, domains_blocked=2,
        pages_crawled=118, pages_failed=17, emails_found=61, contacts_found=38,
        role_emails=14, duplicates_removed=9, low_quality_removed=5, final_leads=3,
        failure_breakdown={"HTTP_403": 4, "TIMEOUT": 2},
        search_intent={"industry": "legal", "city": "chicago", "keywords": ["immigration", "lawyers"]},
        notes=["3 relevant domain(s) exceeded the budget."],
        runtime_seconds=42.5,
    )
    session.add(job)
    session.flush()

    session.add(
        DiscoveredDomain(
            job_id=job.id, domain="chicagoimmigration-law.com", status="CRAWLED",
            company_name="Chicago Immigration Law Group", relevance_score=88,
            pages_crawled=4, emails_found=5, leads_found=3,
        )
    )
    session.add_all([
        Lead(
            job_id=job.id, email="john.smith@chicagoimmigration-law.com",
            email_type=EmailType.PERSONAL_BUSINESS.value, first_name="John", last_name="Smith",
            full_name="John Smith", job_title="Managing Partner",
            company_name="Chicago Immigration Law Group", company_domain="chicagoimmigration-law.com",
            phone="(312) 555-0143", city="Chicago", state="IL", industry="legal",
            lead_score=93, score_reasons=["named_contact", "company_domain"],
            source_url="https://legaldirectory-demo.org/search",
            contact_page_url="https://www.chicagoimmigration-law.com/our-team",
            page_kind="team", all_source_urls=["https://www.chicagoimmigration-law.com/our-team"],
        ),
        Lead(
            job_id=job.id, email="maria.garcia@chicagoimmigration-law.com",
            email_type=EmailType.PERSONAL_BUSINESS.value, first_name="Maria", last_name="Garcia",
            full_name="Maria Garcia", job_title="Senior Associate Attorney",
            company_name="Chicago Immigration Law Group", company_domain="chicagoimmigration-law.com",
            city="Chicago", industry="legal", lead_score=86, score_reasons=["named_contact"],
            source_url="https://legaldirectory-demo.org/search", page_kind="team",
        ),
        Lead(
            job_id=job.id, email="info@lakesidelaw.com", email_type=EmailType.ROLE.value,
            company_name="Lakeside Law Offices", company_domain="lakesidelaw.com",
            city="Chicago", industry="legal", lead_score=48, score_reasons=["generic_role_account"],
            source_url="https://legaldirectory-demo.org/search", page_kind="contact",
        ),
    ])
    session.commit()
    session.close()
    return "seeded-1"


class TestValidationAndSafety:
    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://localhost:8000/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.0.1/",
        ],
    )
    def test_dangerous_urls_are_rejected(self, api_client, url):
        response = api_client.post("/api/leadgen/jobs", json={"source_url": url})
        assert response.status_code in (400, 422)

    def test_empty_url_rejected(self, api_client):
        assert api_client.post("/api/leadgen/jobs", json={"source_url": "  "}).status_code == 422

    def test_health_endpoint(self, api_client):
        response = api_client.get("/health")
        assert response.status_code == 200 and response.json()["status"] == "ok"

    def test_config_exposes_active_limits(self, api_client):
        limits = api_client.get("/api/leadgen/config").json()["limits"]
        assert limits["max_pages_per_domain"] >= 5, "shipping a crippled page budget would be a bug"
        assert limits["max_domains_per_run"] >= 20


class TestJobEndpoints:
    def test_unknown_job_returns_404(self, api_client):
        assert api_client.get("/api/leadgen/jobs/does-not-exist").status_code == 404

    def test_job_response_shape(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}").json()
        assert body["status"] == "COMPLETED"
        assert body["source_type"] == "DIRECTORY"
        assert body["funnel"]["final_leads"] == 3
        assert body["funnel"]["raw_links_found"] == 120
        assert body["search_intent"]["industry"] == "legal"
        assert body["failure_breakdown"]["HTTP_403"] == 4

    def test_stats_endpoint_reports_the_funnel_and_domains(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/stats").json()
        assert body["funnel"]["unique_domains"] == 40
        assert body["email_type_breakdown"]["PERSONAL_BUSINESS"] == 2
        assert body["email_type_breakdown"]["ROLE"] == 1
        assert body["domains"][0]["domain"] == "chicagoimmigration-law.com"
        assert body["score_distribution"]["90-100"] == 1

    def test_cancelling_a_finished_job_conflicts(self, api_client, seeded_job):
        assert api_client.post(f"/api/leadgen/jobs/{seeded_job}/cancel").status_code == 409

    def test_job_list(self, api_client, seeded_job):
        body = api_client.get("/api/leadgen/jobs").json()
        assert any(job["job_id"] == seeded_job for job in body)


class TestLeadEndpoints:
    def test_lists_leads_sorted_by_score(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads").json()
        assert body["total"] == 3
        scores = [lead["lead_score"] for lead in body["items"]]
        assert scores == sorted(scores, reverse=True)

    def test_facets_are_returned_for_filtering(self, api_client, seeded_job):
        facets = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads").json()["facets"]
        assert {f["value"] for f in facets["email_type"]} == {"PERSONAL_BUSINESS", "ROLE"}
        assert any(f["value"] == "Chicago" for f in facets["city"])

    def test_search_filter(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"search": "maria"}).json()
        assert body["total"] == 1 and body["items"][0]["first_name"] == "Maria"

    def test_score_filter(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"min_score": 80}).json()
        assert body["total"] == 2

    def test_email_type_filter(self, api_client, seeded_job):
        body = api_client.get(
            f"/api/leadgen/jobs/{seeded_job}/leads", params={"email_type": "ROLE"}
        ).json()
        assert body["total"] == 1 and body["items"][0]["email"] == "info@lakesidelaw.com"

    def test_has_name_filter(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"has_name": True}).json()
        assert body["total"] == 2

    def test_has_phone_filter(self, api_client, seeded_job):
        body = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"has_phone": True}).json()
        assert body["total"] == 1

    def test_pagination_is_stable(self, api_client, seeded_job):
        first = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"limit": 2, "offset": 0}).json()
        second = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads", params={"limit": 2, "offset": 2}).json()
        ids = [lead["id"] for lead in first["items"] + second["items"]]
        assert len(ids) == len(set(ids)) == 3

    def test_lead_detail_includes_provenance(self, api_client, seeded_job):
        leads = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads").json()["items"]
        detail = api_client.get(f"/api/leadgen/leads/{leads[0]['id']}").json()
        assert detail["source_url"].startswith("https://legaldirectory-demo.org")
        assert detail["contact_page_url"].endswith("/our-team")
        assert detail["page_kind"] == "team"
        assert detail["score_reasons"]


class TestExport:
    def test_csv_export_contains_all_key_fields(self, api_client, seeded_job):
        response = api_client.post("/api/leadgen/export", json={"job_id": seeded_job, "format": "csv"})
        assert response.status_code == 200
        assert "attachment" in response.headers["content-disposition"]

        text = response.content.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
        assert len(rows) == 3
        for column in ("First Name", "Last Name", "Email", "Company", "Lead Score", "Source URL", "Job Title"):
            assert column in rows[0]
        john = next(r for r in rows if r["Email"] == "john.smith@chicagoimmigration-law.com")
        assert john["First Name"] == "John" and john["Job Title"] == "Managing Partner"

    def test_export_respects_filters(self, api_client, seeded_job):
        response = api_client.post(
            "/api/leadgen/export", json={"job_id": seeded_job, "format": "csv", "min_score": 80}
        )
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert len(rows) == 2

    def test_export_selected_ids_only(self, api_client, seeded_job):
        leads = api_client.get(f"/api/leadgen/jobs/{seeded_job}/leads").json()["items"]
        chosen = [leads[0]["id"]]
        response = api_client.post(
            "/api/leadgen/export", json={"job_id": seeded_job, "format": "csv", "lead_ids": chosen}
        )
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert len(rows) == 1

    def test_json_export(self, api_client, seeded_job):
        response = api_client.post("/api/leadgen/export", json={"job_id": seeded_job, "format": "json"})
        payload = json.loads(response.content)
        assert payload["count"] == 3 and len(payload["leads"]) == 3

    def test_xlsx_export_is_a_valid_workbook(self, api_client, seeded_job):
        from openpyxl import load_workbook

        response = api_client.post("/api/leadgen/export", json={"job_id": seeded_job, "format": "xlsx"})
        workbook = load_workbook(io.BytesIO(response.content))
        sheet = workbook.active
        assert sheet.max_row == 4          # header + 3 leads
        assert sheet.cell(row=1, column=1).value == "First Name"

    def test_formula_injection_is_neutralised(self, api_client, seeded_job):
        from app.db.session import SessionLocal
        from app.models.lead import Lead

        session = SessionLocal()
        lead = session.query(Lead).filter_by(email="info@lakesidelaw.com").one()
        lead.company_name = "=cmd|'/c calc'!A1"
        session.commit()
        session.close()

        response = api_client.post("/api/leadgen/export", json={"job_id": seeded_job, "format": "csv"})
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        injected = next(r for r in rows if "calc" in r["Company"])
        assert injected["Company"].startswith("'="), "leading = must be escaped for spreadsheets"

    def test_export_unknown_job_404s(self, api_client):
        response = api_client.post("/api/leadgen/export", json={"job_id": "nope", "format": "csv"})
        assert response.status_code == 404
