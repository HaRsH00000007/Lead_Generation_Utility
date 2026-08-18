"""PHASE 2 - the whole pipeline running in discovery mode.

Covers the path a search query actually takes end to end:

    intent -> expansion -> source selection -> directory scraping
           -> company domains -> multi-page crawl -> contacts -> stored leads

Google is routed but never contacted; the assertions check that at the HTTP
layer, since respx records every request that is made.
"""

from __future__ import annotations

import re

import httpx
import pytest
import respx

from app.discovery.source_registry import SourceRegistry, source_from_dict

TEST_1_QUERY = "Law firms in New York City"
TEST_2_GOOGLE_URL = "https://www.google.com/search?q=Law+firms+in+New+York+City"

DIRECTORY_HTML = """<html><head><title>NYC law firm directory</title></head><body>
<h1>Law firms in New York City</h1>
<p>Verified immigration and corporate law firms serving New York City.</p>
<div class="listing">
  <h2><a href="/biz/hale-brooks">Hale &amp; Brooks LLP</a></h2>
  <p>Immigration law firm, New York, NY</p>
  <a class="website" href="https://halebrooks-demo.com/">Visit Website</a>
</div>
<div class="listing">
  <h2><a href="/biz/kestrel-legal">Kestrel Legal Group</a></h2>
  <p>Corporate law firm, New York, NY</p>
  <a class="website" href="https://kestrel-legal-demo.com/">Visit Website</a>
</div>
</body></html>"""

TEAM_HTML = """<html><head><title>Our Team</title></head><body>
<h1>Our attorneys</h1>
<div class="team-member">
  <h3>John Smith</h3><p>Partner</p>
  <a href="mailto:john@halebrooks-demo.com">john@halebrooks-demo.com</a>
</div>
<div class="team-member">
  <h3>Jane Doe</h3><p>Attorney</p>
  <a href="mailto:jane@halebrooks-demo.com">jane@halebrooks-demo.com</a>
</div>
<div class="team-member">
  <h3>Robert Brown</h3><p>Associate</p>
  <a href="mailto:robert@halebrooks-demo.com">robert@halebrooks-demo.com</a>
</div>
</body></html>"""

CONTACT_HTML = """<html><head><title>Contact Kestrel Legal Group</title></head><body>
<h1>Contact us</h1>
<p>Kestrel Legal Group, 500 Fifth Ave, New York, NY 10110</p>
<a href="mailto:hello@kestrel-legal-demo.com">hello@kestrel-legal-demo.com</a>
</body></html>"""


@pytest.fixture
def discovery_registry(monkeypatch):
    """Point the engine at one fake, fully controllable directory."""
    registry = SourceRegistry((
        source_from_dict({
            "name": "Demo NYC Legal Directory",
            "base_url": "https://nyc-legal-demo.org",
            "source_type": "INDUSTRY_DIRECTORY",
            "scraper_type": "directory",
            "categories": ["legal"],
            "regions": ["US"],
            "supports_search": True,
            "search_url_template": "{base}/search?q={query}",
            "priority": 95,
        }),
    ))
    monkeypatch.setattr("app.discovery.engine.default_registry", lambda: registry)
    return registry


@pytest.mark.asyncio
class TestDiscoveryPipelineEndToEnd:
    def _seed_job(self, db_session, input_value, kind, query):
        from app.models.job import LeadJob

        job = LeadJob(
            job_id="pipeline-test-job",
            source_url=input_value,
            input_kind=kind,
            input_value=input_value,
            search_query=query,
            status="PENDING",
            stage="QUEUED",
            settings_snapshot={},
            search_intent={},
            failure_breakdown={},
            notes=[],
        )
        db_session.add(job)
        db_session.commit()
        return job

    def _routes(self):
        respx.get(url__startswith="https://nyc-legal-demo.org").mock(
            return_value=httpx.Response(200, html=DIRECTORY_HTML))
        respx.get(url__startswith="https://halebrooks-demo.com").mock(
            return_value=httpx.Response(200, html=TEAM_HTML))
        respx.get(url__startswith="https://kestrel-legal-demo.com").mock(
            return_value=httpx.Response(200, html=CONTACT_HTML))

    async def _run(self, db_session, settings_for_tests, input_value, kind, query):
        from app.services.extraction_service import ExtractionPipeline, RunOverrides
        from app.source.analyzer import route_input

        self._seed_job(db_session, input_value, kind, query)
        pipeline = ExtractionPipeline(
            "pipeline-test-job",
            parsed=route_input(input_value),
            config=settings_for_tests,
            overrides=RunOverrides(min_lead_score=0),
        )
        await pipeline.run()
        db_session.expire_all()
        return pipeline

    @respx.mock
    async def test_a_google_url_runs_a_full_discovery_job(
        self, db_session, settings_for_tests, discovery_registry
    ):
        from app.models.job import LeadJob
        from app.models.lead import Lead

        self._routes()
        await self._run(db_session, settings_for_tests, TEST_2_GOOGLE_URL,
                        "SEARCH_URL", TEST_1_QUERY)

        job = db_session.query(LeadJob).one()
        assert job.status == "COMPLETED", job.error
        assert job.sources_scanned > 0
        assert job.businesses_discovered >= 2
        assert job.unique_companies >= 2
        assert job.domains_crawled >= 2
        assert job.final_leads >= 4

        # The whole point: Google was never contacted.
        for call in respx.calls:
            assert "google.com" not in str(call.request.url)

        emails = {lead.email for lead in db_session.query(Lead).all()}
        assert "john@halebrooks-demo.com" in emails
        assert "hello@kestrel-legal-demo.com" in emails

    @respx.mock
    async def test_one_company_yields_many_leads(
        self, db_session, settings_for_tests, discovery_registry
    ):
        """Section 11: three people at one firm must be three leads."""
        from app.models.lead import Lead

        self._routes()
        await self._run(db_session, settings_for_tests, TEST_1_QUERY,
                        "SEARCH_QUERY", TEST_1_QUERY)

        hale = [lead for lead in db_session.query(Lead).all()
                if lead.company_domain == "halebrooks-demo.com"]
        assert len(hale) >= 3, "one firm with three named people must give three leads"
        assert {lead.full_name for lead in hale} >= {"John Smith", "Jane Doe", "Robert Brown"}

    @respx.mock
    async def test_every_lead_records_its_provenance(
        self, db_session, settings_for_tests, discovery_registry
    ):
        """Section 13: a lead must be traceable back to how it was found."""
        from app.models.lead import Lead

        self._routes()
        await self._run(db_session, settings_for_tests, TEST_1_QUERY,
                        "SEARCH_QUERY", TEST_1_QUERY)

        leads = db_session.query(Lead).all()
        assert leads
        for lead in leads:
            assert lead.source_url, f"{lead.email} has no source_url"
            assert lead.source_name == "Demo NYC Legal Directory"
            assert lead.source_type == "INDUSTRY_DIRECTORY"
            assert lead.company_website
            assert lead.discovered_at
            assert lead.company_domain
            assert lead.contact_page_url or lead.discovered_from_url

    @respx.mock
    async def test_no_emails_are_fabricated(
        self, db_session, settings_for_tests, discovery_registry
    ):
        """Section 12: every stored address was actually published on a page."""
        from app.models.lead import Lead

        self._routes()
        await self._run(db_session, settings_for_tests, TEST_1_QUERY,
                        "SEARCH_QUERY", TEST_1_QUERY)

        published: set[str] = set()
        for html in (DIRECTORY_HTML, TEAM_HTML, CONTACT_HTML):
            published.update(re.findall(r"[\w.+-]+@[\w.-]+\.\w+", html))

        leads = db_session.query(Lead).all()
        assert leads
        for lead in leads:
            assert lead.email in published, f"{lead.email} was never published on any page"
            assert lead.is_inferred_email is False

    @respx.mock
    async def test_a_query_with_no_matching_source_fails_honestly(
        self, db_session, settings_for_tests, discovery_registry
    ):
        from app.models.job import LeadJob

        await self._run(db_session, settings_for_tests, "dentists in Boston",
                        "SEARCH_QUERY", "dentists in Boston")

        job = db_session.query(LeadJob).one()
        assert job.status == "COMPLETED"
        assert job.final_leads == 0
        assert any("sources.json" in note for note in job.notes)
        assert respx.calls.call_count == 0, "nothing should be fetched with no source"

    @respx.mock
    async def test_the_discovery_report_is_persisted(
        self, db_session, settings_for_tests, discovery_registry
    ):
        from app.models.job import LeadJob

        self._routes()
        await self._run(db_session, settings_for_tests, TEST_1_QUERY,
                        "SEARCH_QUERY", TEST_1_QUERY)

        report = db_session.query(LeadJob).one().discovery_report
        assert report["intent"]["city"] == "new york city"
        assert report["sources"][0]["name"] == "Demo NYC Legal Directory"
        assert report["queries"]
        assert report["stats"]["unique_domains"] >= 2

    @respx.mock
    async def test_a_direct_url_run_is_unaffected_by_discovery(
        self, db_session, settings_for_tests, directory_html
    ):
        """Section 19: the existing direct-URL path must behave exactly as before."""
        from app.models.job import LeadJob

        respx.get(url__startswith="https://legaldirectory-demo.org").mock(
            return_value=httpx.Response(200, html=directory_html))
        respx.get(url__startswith="https://www.chicagoimmigration-law.com").mock(
            return_value=httpx.Response(200, html=TEAM_HTML))
        respx.route(host__in=("rivera-immigration.net", "northshorevisa.co.uk",
                              "brightspark-marketing.io", "www.lakesidelaw.com")).mock(
            return_value=httpx.Response(404))

        await self._run(db_session, settings_for_tests,
                        "https://legaldirectory-demo.org/search",
                        "DIRECT_WEBPAGE", "")

        job = db_session.query(LeadJob).one()
        assert job.status == "COMPLETED", job.error
        assert job.input_kind == "DIRECT_WEBPAGE"
        # Source *discovery* did not run: the user supplied the only source.
        assert job.sources_scanned == 0
        assert job.queries_generated == 0
        assert job.sources_discovered == 0
        # The original link-discovery funnel is still populated.
        assert job.unique_domains > 0
        assert job.domains_queued > 0
