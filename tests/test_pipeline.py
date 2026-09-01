"""End-to-end pipeline, deduplication, scoring and job lifecycle."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from app.constants import EmailType, JobStatus, SourceType
from app.scraper.deduplicator import deduplicate, person_key
from app.scraper.normalizer import NormalizedLead, build_leads, company_name_key, normalize_title
from app.scraper.scorer import is_low_quality, score_all, score_lead

DIRECTORY = "https://legaldirectory-demo.org"
FIRM = "https://www.chicagoimmigration-law.com"


# ---------------------------------------------------------------------------
# Normalisation + dedupe
# ---------------------------------------------------------------------------

def make_lead(**kwargs) -> NormalizedLead:
    data = {
        "email": "john.smith@acmelaw.com",
        "email_type": EmailType.PERSONAL_BUSINESS.value,
        "first_name": "John",
        "last_name": "Smith",
        "full_name": "John Smith",
        "company_domain": "acmelaw.com",
        "company_name": "Acme Law LLP",
        "all_source_urls": ["https://acmelaw.com/team"],
    }
    data.update(kwargs)
    return NormalizedLead(**data)


class TestNormalisation:
    def test_company_key_ignores_legal_suffix(self):
        assert company_name_key("Acme Law LLP") == company_name_key("Acme Law, LLC")

    def test_title_rejects_sentences(self):
        assert normalize_title("He has practised immigration law in Chicago for over twenty two years now") == ""
        assert normalize_title("  Managing Partner  ") == "Managing Partner"


class TestDeduplication:
    def test_same_email_collapses_to_one_lead(self):
        leads = [
            make_lead(all_source_urls=["https://acmelaw.com/team"]),
            make_lead(all_source_urls=["https://acmelaw.com/contact"], job_title="Managing Partner"),
        ]
        result = deduplicate(leads)
        assert len(result.leads) == 1
        assert result.email_duplicates == 1
        # Provenance is merged, not lost.
        assert set(result.leads[0].all_source_urls) == {
            "https://acmelaw.com/team", "https://acmelaw.com/contact",
        }
        assert result.leads[0].job_title == "Managing Partner"

    def test_same_person_two_addresses_collapses(self):
        primary = make_lead(email="john.smith@acmelaw.com", job_title="Managing Partner")
        alias = make_lead(email="jsmith@acmelaw.com")
        score_all([primary, alias])
        result = deduplicate([primary, alias])
        assert len(result.leads) == 1
        assert result.person_duplicates == 1
        assert any("also:" in entry for entry in result.leads[0].all_source_urls)

    def test_different_people_at_one_company_are_kept_separate(self):
        leads = [
            make_lead(email="john.smith@acmelaw.com", first_name="John", last_name="Smith", full_name="John Smith"),
            make_lead(email="jane.smith@acmelaw.com", first_name="Jane", last_name="Smith", full_name="Jane Smith"),
            make_lead(email="robert.brown@acmelaw.com", first_name="Robert", last_name="Brown", full_name="Robert Brown"),
        ]
        result = deduplicate(leads)
        assert len(result.leads) == 3, "a company must never collapse to a single lead"

    def test_same_name_at_different_companies_kept_separate(self):
        leads = [
            make_lead(email="john.smith@acmelaw.com", company_domain="acmelaw.com"),
            make_lead(email="john.smith@otherfirm.com", company_domain="otherfirm.com"),
        ]
        assert len(deduplicate(leads).leads) == 2

    def test_unnamed_leads_are_never_person_merged(self):
        leads = [
            make_lead(email="info@acmelaw.com", first_name="", last_name="", full_name=""),
            make_lead(email="contact@acmelaw.com", first_name="", last_name="", full_name=""),
        ]
        assert person_key(leads[0]) == ""
        assert len(deduplicate(leads).leads) == 2


class TestScoring:
    def test_named_senior_contact_outranks_role_account(self):
        named = make_lead(job_title="Managing Partner", page_kind="team", confidence=90)
        role = make_lead(email="info@acmelaw.com", email_type=EmailType.ROLE.value,
                         first_name="", last_name="", full_name="")
        score_all([named, role])
        assert named.lead_score > role.lead_score

    def test_free_provider_is_penalised(self):
        business = make_lead()
        free = make_lead(email="johnsmith@gmail.com", company_domain="")
        score_all([business, free])
        assert business.lead_score > free.lead_score
        assert "free_email_provider" in free.score_reasons

    def test_disposable_address_scores_zero(self):
        lead = make_lead(email="john@mailinator.com", company_domain="mailinator.com")
        score, reasons = score_lead(lead)
        assert score == 0 and "disposable_address" in reasons

    def test_reasons_are_recorded(self):
        # website/contact_page_url corroborate company_domain: the +8 is only
        # awarded when the domain claim does not merely mirror the email.
        lead = make_lead(job_title="Managing Partner", page_kind="team", confidence=90,
                         extraction_method="mailto", website="https://acmelaw.com",
                         contact_page_url="https://acmelaw.com/team")
        score, reasons = score_lead(lead)
        assert "named_contact" in reasons
        assert "senior_decision_maker_title" in reasons
        assert "company_domain" in reasons
        assert "email_found_on_team_page" in reasons
        assert 0 <= score <= 100

    def test_noreply_is_dropped_as_low_quality(self):
        lead = make_lead(email="noreply@acmelaw.com", email_type=EmailType.ROLE.value,
                         first_name="", last_name="", full_name="")
        score_all([lead])
        assert is_low_quality(lead, minimum=20)


# ---------------------------------------------------------------------------
# Full pipeline against a mocked website
# ---------------------------------------------------------------------------

def mock_site(mock, directory_html, home_html, team_html, contact_html):
    """Wire up a small fake internet: one directory + one crawlable firm."""
    mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))

    mock.get(f"{DIRECTORY}/search").mock(return_value=httpx.Response(200, html=directory_html))
    mock.get(url__regex=rf"{DIRECTORY}/search\?.*").mock(
        return_value=httpx.Response(200, html=directory_html)
    )

    mock.get(f"{FIRM}/").mock(return_value=httpx.Response(200, html=home_html))
    mock.get(f"{FIRM}/our-team").mock(return_value=httpx.Response(200, html=team_html))
    mock.get(f"{FIRM}/contact").mock(return_value=httpx.Response(200, html=contact_html))
    mock.get(url__regex=rf"{FIRM}/.*").mock(return_value=httpx.Response(404))

    # The other listed firms are unreachable - the run must survive that.
    mock.get(url__regex=r"https://rivera-immigration\.net.*").mock(
        side_effect=httpx.ConnectError("Name or service not known")
    )
    mock.get(url__regex=r"http://northshorevisa\.co\.uk.*").mock(return_value=httpx.Response(403))
    mock.get(url__regex=r"https://brightspark-marketing\.io.*").mock(return_value=httpx.Response(500))
    mock.get(url__regex=r"https://(www\.)?lakesidelaw\.com.*").mock(return_value=httpx.Response(200, html=contact_html))
    mock.route().mock(return_value=httpx.Response(404))


@pytest.fixture
def mocked_internet(directory_html, home_html, team_html, contact_html):
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, directory_html, home_html, team_html, contact_html)
        yield mock


class TestFullPipeline:
    async def test_directory_run_produces_leads(self, db_session, mocked_internet, monkeypatch):
        from app.config import Settings
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="test-job-1", source_url=f"{DIRECTORY}/search", status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        config = Settings(
            respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
            retry_backoff_seconds=0.0, max_pages_per_domain=6, max_total_pages=60,
            max_domains_per_run=10, crawl_source_pagination=False, min_lead_score=20,
        )
        pipeline = ExtractionPipeline("test-job-1", f"{DIRECTORY}/search", config=config)
        await pipeline.run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="test-job-1").one()
        assert stored.status == JobStatus.COMPLETED.value
        assert stored.source_type in (SourceType.DIRECTORY.value, SourceType.COMPANY_LISTING.value)

        leads = db_session.query(Lead).filter_by(job_id=stored.id).all()
        emails = {lead.email for lead in leads}

        # People discovered by crawling the firm's team page.
        assert "john.smith@chicagoimmigration-law.com" in emails
        assert "maria.garcia@chicagoimmigration-law.com" in emails
        assert "priya.patel@chicagoimmigration-law.com" in emails
        # An address published directly on the directory page.
        assert "intake@chicagoimmigration-law.com" in emails
        # The directory's own address is not a prospect.
        assert "support@legaldirectory-demo.org" not in emails
        # noreply is filtered as unusable.
        assert "noreply@chicagoimmigration-law.com" not in emails

        john = next(lead for lead in leads if lead.email == "john.smith@chicagoimmigration-law.com")
        assert john.full_name == "John Smith"
        assert john.job_title == "Managing Partner"
        assert john.company_domain == "chicagoimmigration-law.com"
        assert john.lead_score >= 70
        assert john.source_url == f"{DIRECTORY}/search"
        assert john.contact_page_url.endswith("/our-team")

    async def test_funnel_counters_are_populated(self, db_session, mocked_internet):
        from app.config import Settings
        from app.models.job import LeadJob
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="test-job-2", source_url=f"{DIRECTORY}/search", status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
                          crawl_source_pagination=False)
        await ExtractionPipeline("test-job-2", f"{DIRECTORY}/search", config=config).run()

        db_session.expire_all()
        funnel = db_session.query(LeadJob).filter_by(job_id="test-job-2").one().funnel()
        assert funnel["raw_links_found"] > 0
        assert funnel["unique_domains"] > 0
        assert funnel["relevant_domains"] > 0
        assert funnel["pages_crawled"] > 0
        assert funnel["emails_found"] > 0
        assert funnel["final_leads"] > 0
        # The funnel must only ever narrow.
        assert funnel["final_leads"] <= funnel["emails_found"]
        assert funnel["relevant_domains"] <= funnel["unique_domains"]

    async def test_failures_are_recorded_without_stopping_the_run(self, db_session, mocked_internet):
        from app.config import Settings
        from app.models.job import DiscoveredDomain, LeadJob
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="test-job-3", source_url=f"{DIRECTORY}/search", status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
                          crawl_source_pagination=False)
        await ExtractionPipeline("test-job-3", f"{DIRECTORY}/search", config=config).run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="test-job-3").one()
        assert stored.status == JobStatus.COMPLETED.value, "dead domains must not fail the job"

        domains = db_session.query(DiscoveredDomain).filter_by(job_id=stored.id).all()
        statuses = {d.domain: d.status for d in domains}
        assert statuses.get("rivera-immigration.net") == "FAILED"
        assert stored.final_leads > 0

    async def test_blocked_search_page_fails_honestly(self, db_session, blocked_html):
        from app.config import Settings
        from app.models.job import LeadJob
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="test-job-4", source_url="https://www.google.com/search?q=x",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
            mock.get(url__regex=r"https://www\.google\.com/search.*").mock(
                return_value=httpx.Response(200, html=blocked_html)
            )
            config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0)
            await ExtractionPipeline("test-job-4", "https://www.google.com/search?q=x", config=config).run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="test-job-4").one()
        assert stored.status == JobStatus.FAILED.value
        assert stored.error_code == "BLOCKED"
        assert "bypass" in stored.error.lower() or "interstitial" in stored.error.lower()
        assert stored.final_leads == 0, "a blocked page must never report fabricated results"

    async def test_cancellation_stops_the_run(self, db_session, mocked_internet):
        from app.config import Settings
        from app.models.job import LeadJob
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="test-job-5", source_url=f"{DIRECTORY}/search", status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        cancel = asyncio.Event()
        cancel.set()  # cancelled before it starts
        config = Settings(respect_robots=False, per_host_delay_seconds=0.0, max_retries=0)
        pipeline = ExtractionPipeline("test-job-5", f"{DIRECTORY}/search", config=config, cancel_event=cancel)
        with pytest.raises(asyncio.CancelledError):
            await pipeline.run()

        db_session.expire_all()
        assert db_session.query(LeadJob).filter_by(job_id="test-job-5").one().status == JobStatus.CANCELLED.value
