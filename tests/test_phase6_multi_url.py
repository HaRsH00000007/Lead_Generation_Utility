"""PHASE 6 - several public URLs pasted into one run.

Public URL mode takes a list, not a single address. The guarantees under test:

* the paste is split the way a human would expect (lines, commas, list
  decoration, duplicates);
* every URL is crawled, and companies listed by more than one of them are
  crawled once;
* a page that cannot be read costs only itself - the rest of the run still
  produces leads and the failure is reported rather than hidden;
* a search-engine URL in the middle of the list is still never fetched.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from app.discovery.models import InputKind
from app.source.analyzer import analyze_input, route_input, split_urls

DIR_A = "https://dir-a-demo.org/law-firms"
DIR_B = "https://dir-b-demo.org/legal"
GOOGLE_URL = "https://www.google.com/search?q=Law+firms+in+New+York+City"

# Directory A lists Hale & Brooks and Kestrel.
DIR_A_HTML = """<html><head><title>Directory A - NYC law firms</title></head><body>
<h1>Law firms in New York City</h1>
<div class="listing">
  <h2>Hale &amp; Brooks LLP</h2>
  <p>Immigration law firm, New York, NY</p>
  <a class="website" href="https://halebrooks-demo.com/">Visit Website</a>
</div>
<div class="listing">
  <h2>Kestrel Legal Group</h2>
  <p>Corporate law firm, New York, NY</p>
  <a class="website" href="https://kestrel-legal-demo.com/">Visit Website</a>
</div>
</body></html>"""

# Directory B lists Kestrel again - the overlap - plus Marlow.
DIR_B_HTML = """<html><head><title>Directory B - NYC legal</title></head><body>
<h1>Law firms in New York City</h1>
<div class="listing">
  <h2>Kestrel Legal Group</h2>
  <p>Corporate law firm, New York, NY</p>
  <a class="website" href="https://kestrel-legal-demo.com/">Visit Website</a>
</div>
<div class="listing">
  <h2>Marlow &amp; Finch</h2>
  <p>Employment law firm, New York, NY</p>
  <a class="website" href="https://marlow-legal-demo.com/">Visit Website</a>
</div>
</body></html>"""

TEAM_HTML = """<html><head><title>Our Team</title></head><body>
<h1>Our attorneys</h1>
<div class="team-member">
  <h3>John Smith</h3><p>Partner</p>
  <a href="mailto:john@halebrooks-demo.com">john@halebrooks-demo.com</a>
</div>
</body></html>"""

CONTACT_HTML = """<html><head><title>Contact Kestrel Legal Group</title></head><body>
<h1>Contact us</h1>
<p>Kestrel Legal Group, 500 Fifth Ave, New York, NY 10110</p>
<a href="mailto:hello@kestrel-legal-demo.com">hello@kestrel-legal-demo.com</a>
</body></html>"""

MARLOW_HTML = """<html><head><title>Contact Marlow &amp; Finch</title></head><body>
<h1>Contact</h1>
<p>Marlow &amp; Finch, 90 Broad St, New York, NY 10004</p>
<a href="mailto:hello@marlow-legal-demo.com">hello@marlow-legal-demo.com</a>
</body></html>"""


# ---------------------------------------------------------------------------
# splitting the paste
# ---------------------------------------------------------------------------

class TestSplittingThePaste:
    def test_newlines_commas_and_semicolons_all_separate(self):
        assert split_urls("https://a-demo.com/x\nhttps://b-demo.com/y") == [
            "https://a-demo.com/x", "https://b-demo.com/y"]
        assert split_urls("https://a-demo.com/x, https://b-demo.com/y") == [
            "https://a-demo.com/x", "https://b-demo.com/y"]
        assert split_urls("https://a-demo.com/x; https://b-demo.com/y") == [
            "https://a-demo.com/x", "https://b-demo.com/y"]

    def test_list_decoration_is_stripped(self):
        pasted = "1. https://a-demo.com/x\n- https://b-demo.com/y\n* https://c-demo.com/z"
        assert split_urls(pasted) == [
            "https://a-demo.com/x", "https://b-demo.com/y", "https://c-demo.com/z"]

    def test_the_same_url_twice_is_crawled_once(self):
        assert split_urls("https://a-demo.com/x\nhttps://A-DEMO.com/x") == [
            "https://a-demo.com/x"]

    def test_a_phrase_stays_one_entry(self):
        """A line of prose must not scatter into one entry per word."""
        assert split_urls("Law firms in New York City") == ["Law firms in New York City"]

    def test_several_urls_on_one_line_still_split(self):
        assert split_urls("https://a-demo.com/x https://b-demo.com/y") == [
            "https://a-demo.com/x", "https://b-demo.com/y"]


# ---------------------------------------------------------------------------
# routing a list
# ---------------------------------------------------------------------------

class TestRoutingAListOfUrls:
    def test_public_url_mode_accepts_several(self):
        parsed = route_input(f"{DIR_A}\n{DIR_B}", "url")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE
        assert parsed.source_urls == [DIR_A, DIR_B]
        assert parsed.is_multi_source is True
        assert parsed.source_label == "2 Public Webpages"

    def test_one_url_is_unchanged(self):
        parsed = route_input(DIR_A, "url")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE
        assert parsed.source_urls == [DIR_A]
        assert parsed.is_multi_source is False
        assert parsed.source_label == "Public Webpage"

    def test_a_bad_line_is_reported_not_fatal(self):
        parsed = route_input(f"{DIR_A}\nnot a url at all\n{DIR_B}", "url")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE
        assert parsed.source_urls == [DIR_A, DIR_B]
        assert [entry["url"] for entry in parsed.skipped] == ["not a url at all"]

    def test_a_search_engine_url_in_the_list_is_skipped(self):
        parsed = route_input(f"{DIR_A}\n{GOOGLE_URL}\n{DIR_B}", "url")
        assert parsed.source_urls == [DIR_A, DIR_B]
        assert GOOGLE_URL in [entry["url"] for entry in parsed.skipped]
        assert "never crawled" in parsed.skipped[0]["reason"]

    def test_a_list_of_nothing_usable_is_invalid(self):
        parsed = route_input("not a url\nalso not a url", "url")
        assert parsed.kind is InputKind.INVALID
        assert parsed.error

    def test_a_single_phrase_still_gets_the_old_message(self):
        parsed = route_input("Law firms in New York City", "url")
        assert parsed.kind is InputKind.INVALID
        assert "not a URL" in parsed.error

    def test_auto_detect_recognises_a_pasted_list(self):
        parsed = analyze_input(f"{DIR_A}\n{DIR_B}")
        assert parsed.kind is InputKind.DIRECT_WEBPAGE
        assert parsed.source_urls == [DIR_A, DIR_B]

    def test_auto_detect_still_reads_a_phrase_as_a_query(self):
        parsed = analyze_input("RPO companies in New York City")
        assert parsed.kind is InputKind.SEARCH_QUERY


# ---------------------------------------------------------------------------
# the whole run
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCrawlingSeveralSources:
    def _seed_job(self, db_session, parsed):
        from app.models.job import LeadJob

        job = LeadJob(
            job_id="multi-url-job",
            source_url=parsed.source_urls[0],
            source_urls=list(parsed.source_urls),
            input_kind=parsed.kind.value,
            input_value="\n".join(parsed.source_urls),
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

    def _company_routes(self):
        respx.get(url__startswith="https://halebrooks-demo.com").mock(
            return_value=httpx.Response(200, html=TEAM_HTML))
        respx.get(url__startswith="https://kestrel-legal-demo.com").mock(
            return_value=httpx.Response(200, html=CONTACT_HTML))
        respx.get(url__startswith="https://marlow-legal-demo.com").mock(
            return_value=httpx.Response(200, html=MARLOW_HTML))

    async def _run(self, db_session, settings_for_tests, pasted):
        from app.services.extraction_service import ExtractionPipeline, RunOverrides

        parsed = route_input(pasted, "url")
        self._seed_job(db_session, parsed)
        pipeline = ExtractionPipeline(
            "multi-url-job",
            parsed=parsed,
            config=settings_for_tests,
            overrides=RunOverrides(min_lead_score=0),
        )
        await pipeline.run()
        db_session.expire_all()
        return pipeline

    @respx.mock
    async def test_both_pages_are_crawled_and_companies_merged(
        self, db_session, settings_for_tests
    ):
        from app.models.job import DiscoveredDomain, LeadJob, SourcePage
        from app.models.lead import Lead

        respx.get(url__startswith="https://dir-a-demo.org").mock(return_value=httpx.Response(200, html=DIR_A_HTML))
        respx.get(url__startswith="https://dir-b-demo.org").mock(return_value=httpx.Response(200, html=DIR_B_HTML))
        self._company_routes()

        await self._run(db_session, settings_for_tests, f"{DIR_A}\n{DIR_B}")

        job = db_session.query(LeadJob).one()
        assert job.status == "COMPLETED", job.error

        # Both pastes were fetched and recorded as sources.
        source_urls = {page.url for page in db_session.query(SourcePage).all()}
        assert DIR_A in source_urls and DIR_B in source_urls

        # Kestrel is listed by both directories and must be queued once.
        domains = [row.domain for row in db_session.query(DiscoveredDomain).all()]
        assert {"halebrooks-demo.com", "kestrel-legal-demo.com",
                "marlow-legal-demo.com"} <= set(domains)
        assert len(domains) == len(set(domains)), "a shared company was queued twice"
        assert domains.count("kestrel-legal-demo.com") == 1

        # Leads come from companies found on either page.
        emails = {lead.email for lead in db_session.query(Lead).all()}
        assert "john@halebrooks-demo.com" in emails      # only directory A listed it
        assert "hello@marlow-legal-demo.com" in emails   # only directory B listed it

    @respx.mock
    async def test_one_unreadable_page_does_not_sink_the_run(
        self, db_session, settings_for_tests
    ):
        from app.models.job import LeadJob
        from app.models.lead import Lead

        respx.get(url__startswith="https://dir-a-demo.org").mock(return_value=httpx.Response(200, html=DIR_A_HTML))
        respx.get(url__startswith="https://dir-b-demo.org").mock(return_value=httpx.Response(503))
        self._company_routes()

        await self._run(db_session, settings_for_tests, f"{DIR_A}\n{DIR_B}")

        job = db_session.query(LeadJob).one()
        assert job.status == "COMPLETED", job.error
        # The failure is stated, not swallowed.
        assert any(DIR_B in note for note in job.notes), job.notes
        assert job.failure_breakdown, "the unreadable page must be counted"
        # Directory A's companies still produced leads.
        emails = {lead.email for lead in db_session.query(Lead).all()}
        assert "john@halebrooks-demo.com" in emails

    @respx.mock
    async def test_a_single_unreadable_page_still_fails_the_run(
        self, db_session, settings_for_tests
    ):
        """One URL in, one URL unreadable: there is nothing left to do."""
        from app.models.job import LeadJob

        respx.get(url__startswith="https://dir-a-demo.org").mock(return_value=httpx.Response(503))

        await self._run(db_session, settings_for_tests, DIR_A)

        job = db_session.query(LeadJob).one()
        assert job.status == "FAILED"
        assert job.error


# ---------------------------------------------------------------------------
# the API
# ---------------------------------------------------------------------------

class TestMultiUrlApi:
    @respx.mock
    def test_a_job_records_every_pasted_url(self, api_client):
        respx.get(url__startswith="https://dir-a-demo.org").mock(return_value=httpx.Response(200, html=DIR_A_HTML))
        respx.get(url__startswith="https://dir-b-demo.org").mock(return_value=httpx.Response(200, html=DIR_B_HTML))

        response = api_client.post(
            "/api/leadgen/jobs",
            json={"input": f"{DIR_A}\n{DIR_B}", "input_type": "url"},
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["input_kind"] == "DIRECT_WEBPAGE"
        assert body["source_urls"] == [DIR_A, DIR_B]
        assert body["source_url"] == DIR_A

    @respx.mock
    def test_analyze_preflights_every_url(self, api_client):
        respx.get(url__startswith="https://dir-a-demo.org").mock(return_value=httpx.Response(200, html=DIR_A_HTML))
        respx.get(url__startswith="https://dir-b-demo.org").mock(return_value=httpx.Response(200, html=DIR_B_HTML))

        response = api_client.post(
            "/api/leadgen/analyze",
            json={"input": f"{DIR_A}\n{DIR_B}\n{GOOGLE_URL}", "input_type": "url"},
        )
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["urls"] == [DIR_A, DIR_B]
        assert [page["url"] for page in body["pages"]] == [DIR_A, DIR_B]
        assert all(page["reachable"] for page in body["pages"])
        # The Google URL is reported as skipped, and was never requested.
        assert [entry["name"] for entry in body["skipped_urls"]] == [GOOGLE_URL]
        for call in respx.calls:
            assert "google.com" not in str(call.request.url)

    def test_a_scheme_on_the_second_line_is_still_rejected(self, api_client):
        response = api_client.post(
            "/api/leadgen/jobs",
            json={"input": f"{DIR_A}\nfile:///etc/passwd", "input_type": "url"},
        )
        assert response.status_code == 422
        assert "file" in response.text
