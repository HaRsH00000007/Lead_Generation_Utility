"""PHASE 10 - pipeline resilience: nothing a run has earned may be lost.

Four audited failures, four fixes under test here:

1. Leads lived only in memory until the final store, so a run killed
   mid-crawl lost every lead its finished domains had found. Domains now
   checkpoint their leads the moment they complete, and the final store
   reconciles the snapshot with the canonical end-of-run dedupe.
2. One bad row rolled back the whole final insert. Storage is now chunked
   and a bad row costs only itself.
3. A job killed by the wall-clock timeout was recorded as CANCELLED
   "by user" - a lie. It now ends FAILED with error code JOB_TIMEOUT,
   while a genuine user cancel still ends CANCELLED.
4. DELETE on a running job yanked the row out from under the live pipeline.
   The route now waits for the pipeline to unwind first, and a pipeline
   whose row is gone aborts quietly instead of raising PIPELINE_ERROR.
"""

from __future__ import annotations

import asyncio
import time

import pytest
import respx

from app.constants import EmailType, JobStatus
from app.scraper.deduplicator import deduplicate
from app.scraper.normalizer import NormalizedLead
from app.scraper.scorer import is_low_quality, score_all

from test_pipeline import DIRECTORY, mock_site

FIRM_DOMAIN = "chicagoimmigration-law.com"


@pytest.fixture
def mocked_internet(directory_html, home_html, team_html, contact_html):
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, directory_html, home_html, team_html, contact_html)
        yield mock


def fast_settings(**overrides):
    from app.config import Settings

    base = dict(
        respect_robots=False, per_host_delay_seconds=0.0, max_retries=0,
        retry_backoff_seconds=0.0, max_pages_per_domain=6, max_total_pages=60,
        max_domains_per_run=10, crawl_source_pagination=False, min_lead_score=20,
    )
    base.update(overrides)
    return Settings(**base)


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


# ---------------------------------------------------------------------------
# 1: incremental checkpointing - a killed run keeps what it earned
# ---------------------------------------------------------------------------

class TestCheckpointPersistence:
    async def test_a_cancelled_run_keeps_leads_from_domains_already_crawled(
        self, db_session, mocked_internet
    ):
        """The total-loss bug: before checkpointing, this run stored nothing."""
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="ckpt-1", source_url=f"{DIRECTORY}/search",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        pipeline = ExtractionPipeline("ckpt-1", f"{DIRECTORY}/search", config=fast_settings())
        # Kill the run the moment the crawlable firm finishes - exactly the
        # point where the old code still had every lead only in memory.
        persist = pipeline._persist_domain_result

        async def cancel_after_firm(target, result, leads_found):
            await persist(target, result, leads_found)
            if target.domain == FIRM_DOMAIN:
                pipeline.cancel_event.set()

        pipeline._persist_domain_result = cancel_after_firm
        with pytest.raises(asyncio.CancelledError):
            await pipeline.run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="ckpt-1").one()
        assert stored.status == JobStatus.CANCELLED.value

        leads = db_session.query(Lead).filter_by(job_id=stored.id).all()
        emails = {lead.email for lead in leads}
        assert "john.smith@chicagoimmigration-law.com" in emails, (
            "a killed run must keep the leads its finished domains found"
        )
        assert "maria.garcia@chicagoimmigration-law.com" in emails
        # The funnel reflects what actually survived into the database.
        assert stored.final_leads == len(leads)
        for lead in leads:
            assert lead.lead_score >= 20, "checkpointed rows are scored and filtered"

    async def test_a_completed_run_stores_each_lead_exactly_once(
        self, db_session, mocked_internet
    ):
        """Checkpoint rows plus the final store must never double up."""
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="ckpt-2", source_url=f"{DIRECTORY}/search",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        await ExtractionPipeline("ckpt-2", f"{DIRECTORY}/search", config=fast_settings()).run()

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="ckpt-2").one()
        assert stored.status == JobStatus.COMPLETED.value

        leads = db_session.query(Lead).filter_by(job_id=stored.id).all()
        emails = [lead.email for lead in leads]
        assert len(emails) == len(set(emails)), "no lead may be stored twice"
        assert stored.final_leads == len(leads)
        # Reconciliation refreshed the checkpoint rows with their final,
        # fully merged field values.
        john = next(l for l in leads if l.email == "john.smith@chicagoimmigration-law.com")
        assert john.job_title == "Managing Partner"

    async def test_final_store_removes_checkpoint_rows_the_dedupe_merged_away(
        self, db_session
    ):
        """A person checkpointed at a weaker address must not survive twice."""
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="ckpt-3", source_url="https://acmelaw.com/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        pipeline = ExtractionPipeline("ckpt-3", "https://acmelaw.com/",
                                      config=fast_settings())
        weaker = make_lead(email="jsmith@acmelaw.com")
        stronger = make_lead(email="john.smith@acmelaw.com", job_title="Managing Partner")
        await pipeline._checkpoint_leads([weaker])
        await pipeline._checkpoint_leads([stronger])

        # Mid-run snapshots are allowed to be approximate: both are stored.
        assert db_session.query(Lead).filter_by(job_id=job.id).count() == 2

        # The end of the run decides canonically, exactly as _back_half does.
        result = deduplicate([weaker, stronger])
        kept = [l for l in score_all(result.leads) if not is_low_quality(l, 20)]
        await asyncio.to_thread(pipeline._store_leads, kept)

        db_session.expire_all()
        rows = db_session.query(Lead).filter_by(job_id=job.id).all()
        assert [row.email for row in rows] == ["john.smith@acmelaw.com"], (
            "the merged-away address must be reconciled out of the database"
        )

    async def test_one_bad_row_does_not_roll_back_the_batch(self, db_session):
        """A row that trips the unique index costs only itself."""
        from app.models.job import LeadJob
        from app.models.lead import Lead
        from app.services.extraction_service import ExtractionPipeline

        job = LeadJob(job_id="ckpt-4", source_url="https://acmelaw.com/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        pipeline = ExtractionPipeline("ckpt-4", "https://acmelaw.com/",
                                      config=fast_settings())
        first = pipeline._lead_row_values(make_lead(email="a@acmelaw.com"))
        duplicate = dict(first)  # violates the (job_id, email) unique index
        second = pipeline._lead_row_values(make_lead(
            email="b@acmelaw.com", first_name="Jane", last_name="Smith",
            full_name="Jane Smith"))

        await asyncio.to_thread(pipeline._persist_lead_rows, [first, duplicate, second])

        rows = db_session.query(Lead).filter_by(job_id=job.id).all()
        assert {row.email for row in rows} == {"a@acmelaw.com", "b@acmelaw.com"}, (
            "the rows around the bad one must all be stored"
        )


# ---------------------------------------------------------------------------
# 2: the geo probe heartbeats while it works
# ---------------------------------------------------------------------------

class TestGeoProbeHeartbeat:
    @respx.mock
    async def test_the_probe_stage_reports_progress(self, db_session):
        """A minutes-long probe over hundreds of companies must not look wedged."""
        import httpx

        from app.crawler.config import CrawlConfig, CrawlEngine
        from app.discovery.engine import DiscoveryOutcome
        from app.discovery.models import BusinessCandidate, StructuredIntent
        from app.models.job import LeadJob
        from app.scraper.fetcher import Fetcher
        from app.services.extraction_service import ExtractionPipeline

        for i in range(3):
            respx.get(url__startswith=f"https://firm{i}-demo.com").mock(
                return_value=httpx.Response(
                    200,
                    html="<html><body><address>1441 Broadway, New York, NY 10018"
                         "</address></body></html>",
                )
            )

        job = LeadJob(job_id="geo-hb", source_url="https://firm0-demo.com/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        config = fast_settings()
        pipeline = ExtractionPipeline("geo-hb", "https://firm0-demo.com/", config=config)
        pipeline.crawl_config = CrawlConfig(engine=CrawlEngine.HTTPX,
                                            geo_probe_enabled=True)
        messages: list[str] = []
        set_status = pipeline._set_status

        async def spy(status, stage, progress, message, **kwargs):
            messages.append(message)
            await set_status(status, stage, progress, message, **kwargs)

        pipeline._set_status = spy

        outcome = DiscoveryOutcome(businesses=[
            BusinessCandidate(company_name=f"F{i}", domain=f"firm{i}-demo.com",
                              website_url=f"https://firm{i}-demo.com/")
            for i in range(3)
        ])
        intent = StructuredIntent(raw_query="accounting firms in New York City",
                                  industry="accounting", city="new york city",
                                  country="US")
        async with Fetcher(config, crawl_config=pipeline.crawl_config) as fetcher:
            await pipeline._geo_probe(fetcher, outcome, intent)

        assert any("probed" in message for message in messages), (
            "the probe stage must write progress heartbeats"
        )


# ---------------------------------------------------------------------------
# 3: a timeout kill is a failure, not a user cancel
# ---------------------------------------------------------------------------

class TestTimeoutVersusUserCancel:
    async def test_a_timed_out_job_ends_failed_with_job_timeout(
        self, db_session, monkeypatch
    ):
        from app.discovery.models import InputKind
        from app.models.job import LeadJob
        from app.models.schemas import JobCreateRequest
        from app.services import job_service
        from app.services.extraction_service import ExtractionPipeline
        from app.source.models import ParsedSource

        job = LeadJob(job_id="timeout-1", source_url="https://demo-slow.example/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        # A proxy rather than mutating the singleton: job_timeout_seconds is
        # an int field, and the pipeline re-validates Settings from a dump.
        class FastTimeoutSettings:
            job_timeout_seconds = 0.1

            def __getattr__(self, name):
                from app.config import settings as real_settings

                return getattr(real_settings, name)

        monkeypatch.setattr(job_service, "settings", FastTimeoutSettings())

        async def slow_run(self):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                # Exactly what the real pipeline does while being torn down:
                # it writes CANCELLED before the runner can say otherwise.
                await self._finish_cancelled()
                raise

        monkeypatch.setattr(ExtractionPipeline, "run", slow_run)

        request = JobCreateRequest(input_value="https://demo-slow.example/")
        parsed = ParsedSource(url="https://demo-slow.example/",
                              kind=InputKind.DIRECT_WEBPAGE)
        await job_service.start_job("timeout-1", request, parsed)
        task = job_service.registry.task_for("timeout-1")
        assert task is not None
        await asyncio.wait({task}, timeout=5)

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="timeout-1").one()
        assert stored.status == JobStatus.FAILED.value, (
            "a timeout kill is a failure, not a cancellation the user asked for"
        )
        assert stored.error_code == "JOB_TIMEOUT"
        assert "time limit" in stored.error

    async def test_a_user_cancel_still_ends_cancelled(self, db_session, monkeypatch):
        from app.discovery.models import InputKind
        from app.models.job import LeadJob
        from app.models.schemas import JobCreateRequest
        from app.services import job_service
        from app.services.extraction_service import ExtractionPipeline
        from app.source.models import ParsedSource

        job = LeadJob(job_id="cancel-1", source_url="https://demo-slow.example/",
                      status=JobStatus.PENDING.value)
        db_session.add(job)
        db_session.commit()

        async def cooperative_run(self):
            await self.cancel_event.wait()
            await self._finish_cancelled()
            raise asyncio.CancelledError()

        monkeypatch.setattr(ExtractionPipeline, "run", cooperative_run)

        request = JobCreateRequest(input_value="https://demo-slow.example/")
        parsed = ParsedSource(url="https://demo-slow.example/",
                              kind=InputKind.DIRECT_WEBPAGE)
        await job_service.start_job("cancel-1", request, parsed)
        task = job_service.registry.task_for("cancel-1")
        assert task is not None
        await asyncio.sleep(0.05)  # let the runner reach the pipeline

        assert await job_service.cancel_job("cancel-1") is True
        await asyncio.wait({task}, timeout=5)

        db_session.expire_all()
        stored = db_session.query(LeadJob).filter_by(job_id="cancel-1").one()
        assert stored.status == JobStatus.CANCELLED.value
        assert stored.error_code != "JOB_TIMEOUT"


# ---------------------------------------------------------------------------
# 4: DELETE on a running job waits for the pipeline to unwind
# ---------------------------------------------------------------------------

class TestDeleteRunningJob:
    def test_deleting_a_running_job_stops_it_before_the_row_goes(
        self, api_client, monkeypatch
    ):
        from app.api import routes as routes_module
        from app.services.extraction_service import ExtractionPipeline
        from app.services.job_service import registry

        # Offline suite: skip the real DNS lookup the SSRF guard performs.
        monkeypatch.setattr(routes_module, "validate_url", lambda url, **kwargs: None)

        async def cooperative_run(self):
            from app.constants import JobStage

            await self._set_status(JobStatus.RUNNING, JobStage.CRAWLING, 50,
                                   "Crawling websites...")
            try:
                await asyncio.wait_for(self.cancel_event.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            if self.cancel_event.is_set():
                await self._finish_cancelled()
                raise asyncio.CancelledError()

        monkeypatch.setattr(ExtractionPipeline, "run", cooperative_run)

        created = api_client.post("/api/leadgen/jobs",
                                  json={"input_value": "https://demo-firm.example/team"})
        assert created.status_code == 202
        job_id = created.json()["job_id"]

        for _ in range(250):
            if api_client.get(f"/api/leadgen/jobs/{job_id}").json()["status"] == "RUNNING":
                break
            time.sleep(0.02)
        else:
            pytest.fail("the fake pipeline never reported RUNNING")

        response = api_client.delete(f"/api/leadgen/jobs/{job_id}")
        assert response.status_code == 204
        assert api_client.get(f"/api/leadgen/jobs/{job_id}").status_code == 404
        assert not registry.is_running(job_id), (
            "the pipeline must have unwound before the row was deleted"
        )

    async def test_a_pipeline_whose_job_row_is_gone_aborts_quietly(
        self, db_session, mocked_internet
    ):
        """No row means nobody to report to: abort, not PIPELINE_ERROR."""
        from app.services.extraction_service import ExtractionPipeline

        pipeline = ExtractionPipeline("ghost-job", f"{DIRECTORY}/search",
                                      config=fast_settings())
        failures: list[str] = []
        finish_failed = pipeline._finish_failed

        async def spy(error, code, hint=""):
            failures.append(code)
            await finish_failed(error, code, hint=hint)

        pipeline._finish_failed = spy
        await pipeline.run()  # must not raise

        assert failures == [], "a missing job row is an abort, not a pipeline error"
