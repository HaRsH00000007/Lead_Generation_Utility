"""End-to-end: admit -> crawl -> quality -> metrics -> export, fully offline.

HTTP is mocked with respx exactly as the legacy suite does; every HTML input is
a repository fixture. No test touches the live internet.
"""

from __future__ import annotations

import csv

import httpx
import pytest
import respx

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)

# The crawler seeds from the PSL-canonical (registrable) domain, so mocks must
# answer the non-www host.
FIRM = "https://chicagoimmigration-law.com"
DEAD = "https://deadco-nowhere.com"


def _candidate(url, source="test"):
    from pipeline.frontier import Candidate
    return Candidate(url=url, source=source)


@pytest.fixture
def mocked_firm(home_html, team_html, contact_html):
    """A single crawlable company site plus a catch-all 404 internet."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
        mock.get(f"{FIRM}/").mock(return_value=httpx.Response(200, html=home_html))
        mock.get(f"{FIRM}/our-team").mock(return_value=httpx.Response(200, html=team_html))
        mock.get(f"{FIRM}/contact").mock(return_value=httpx.Response(200, html=contact_html))
        mock.get(url__regex=rf"{FIRM}/.*").mock(return_value=httpx.Response(404))
        mock.route().mock(return_value=httpx.Response(404))  # everything else 404s
        yield mock


async def test_full_pass_crawls_stores_reports_exports(pipeline_db, mocked_firm, tmp_path):
    from pipeline import export, frontier, metrics
    from pipeline.db import session_scope
    from pipeline.models import Company, CompanyState, Contact
    from pipeline.orchestrator import drain_once
    from sqlalchemy import func, select

    admit = frontier.admit([_candidate(FIRM)])
    assert admit.accepted == 1

    result = await drain_once()
    assert result["crawled"] == 1
    assert result["stored"] >= 3

    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "chicagoimmigration-law.com"))
        assert company.state == CompanyState.CRAWLED.value
        assert company.crawled_at is not None
        assert company.pages_crawled > 0
        # Published geography is populated from the crawled leads, not the
        # (empty) discovery guess.
        assert company.city == "Chicago"
        assert company.state_region == "IL"
        assert company.country == "US"

        emails = set(s.scalars(select(Contact.email)).all())
        db_contacts = int(s.scalar(select(func.count()).select_from(Contact)))
        named = s.scalars(select(Contact).where(Contact.full_name != "")).all()

    # People discovered by crawling the team page.
    assert "john.smith@chicagoimmigration-law.com" in emails
    assert "maria.garcia@chicagoimmigration-law.com" in emails
    assert "priya.patel@chicagoimmigration-law.com" in emails
    # An address published on the contact page.
    assert "intake@chicagoimmigration-law.com" in emails
    # NOTE: unlike the legacy pipeline, the quality stage never DROPS a contact
    # (low-value addresses are kept, flagged). So role/noreply addresses may be
    # stored; we only assert the named prospects are present and well-formed.
    # Every "named" contact really carries a full name.
    assert all(c.full_name for c in named)
    john = next(c for c in named if c.email == "john.smith@chicagoimmigration-law.com")
    assert john.full_name == "John Smith"

    # Metrics reflect the same universe.
    snap = metrics.snapshot()
    assert snap["unique_companies"] == 1
    assert snap["companies_by_state"]["CRAWLED"] == 1
    assert snap["total_contacts"] == db_contacts
    assert snap["named_contacts"] == len(named)
    assert snap["crawled_last_24h"] == 1

    # Export writes one CSV row per contact (plus a header).
    out = tmp_path / "contacts.csv"
    n = export.export_contacts(str(out))
    assert n == db_contacts
    rows = list(csv.reader(out.open(encoding="utf-8-sig")))
    assert len(rows) == db_contacts + 1  # header + data
    assert rows[0][0] == "email"

    # Company export is self-consistent too.
    comp_out = tmp_path / "companies.csv"
    assert export.export_companies(str(comp_out)) == 1

    # us_only keeps this US-published company and its contacts.
    assert export.export_companies(str(tmp_path / "us_companies.csv"), us_only=True) == 1
    assert export.export_contacts(str(tmp_path / "us_contacts.csv"), us_only=True) == db_contacts


async def test_dead_domain_ends_failed_without_crashing(pipeline_db, tmp_path):
    from pipeline import frontier
    from pipeline.db import session_scope
    from pipeline.models import Company, CompanyState, Contact
    from pipeline.orchestrator import drain_once
    from sqlalchemy import func, select

    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r".*/robots\.txt").mock(return_value=httpx.Response(404))
        mock.route().mock(return_value=httpx.Response(404))  # 404 everywhere

        frontier.admit([_candidate(DEAD)])
        result = await drain_once()  # must not raise

    assert result["crawled"] == 1
    assert result["stored"] == 0
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "deadco-nowhere.com"))
        assert company.state == CompanyState.FAILED.value
        assert int(s.scalar(select(func.count()).select_from(Contact))) == 0


async def test_drain_once_is_idempotent_on_empty_queue(pipeline_db):
    from pipeline.orchestrator import drain_once
    result = await drain_once()
    assert result == {"crawled": 0, "stored": 0}


async def test_run_discovery_routes_queries_to_matching_feeders(pipeline_db):
    """A pattern query goes only to the index feeder, a term query only to the
    directory feeder - no feeder is handed a shape it cannot use."""
    from pipeline.feeders.base import Feeder
    from pipeline.frontier import Candidate
    from pipeline.orchestrator import run_discovery

    class _RecordingFeeder(Feeder):
        def __init__(self, name, wants):
            self.name = name
            self._wants = wants
            self.seen = []

        def available(self):
            return True

        def handles(self, query):
            return self._wants in query

        async def candidates(self, query):
            self.seen.append(query)
            yield [Candidate(url=f"https://{self.name}-{len(self.seen)}.com/",
                             source=self.name)]

    index = _RecordingFeeder("index_like", "pattern")
    directory = _RecordingFeeder("directory_like", "term")
    queries = [{"pattern": "*.cpa/"}, {"term": "cpa firms", "location": "NYC"}]

    await run_discovery([index, directory], queries)

    assert [q.get("pattern") for q in index.seen] == ["*.cpa/"]
    assert index.seen and all("term" not in q for q in index.seen)
    assert [q.get("term") for q in directory.seen] == ["cpa firms"]
    assert directory.seen and all("pattern" not in q for q in directory.seen)
