"""Frontier: canonicalization, rejection, dedup, upsert, enrichment, counting."""

from __future__ import annotations

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)


def _cand(url, **kw):
    from pipeline.frontier import Candidate
    kw.setdefault("source", "test")
    return Candidate(url=url, **kw)


def test_canonical_domain_psl(pipeline_db):
    from pipeline.frontier import canonical_domain
    assert canonical_domain("https://www.acme-widgets.com") == "acme-widgets.com"
    assert canonical_domain("https://acme-widgets.com/team") == "acme-widgets.com"
    assert canonical_domain("https://blog.acme.co.uk") == "acme.co.uk"


def test_www_and_path_collapse_to_one_company(pipeline_db):
    from pipeline import frontier
    res = frontier.admit([
        _cand("https://www.acme-widgets.com"),
        _cand("https://acme-widgets.com/contact"),
    ])
    assert res.accepted == 1
    assert res.duplicates == 0
    assert frontier.universe_size() == 1
    # Exactly one crawl task for the single canonical domain.
    from pipeline.queue import depth
    assert depth("crawl") == 1


def test_blocklisted_domains_rejected(pipeline_db):
    from pipeline import frontier
    res = frontier.admit([
        _cand("https://facebook.com/some-biz"),
        _cand("https://www.linkedin.com/company/acme"),
    ])
    assert res.accepted == 0
    assert res.rejected == 2
    assert frontier.universe_size() == 0


def test_unsafe_urls_rejected(pipeline_db):
    from pipeline import frontier
    res = frontier.admit([
        _cand("javascript:alert(1)"),
        _cand("http://127.0.0.1"),
        _cand("http://192.168.0.1"),
    ])
    assert res.accepted == 0
    assert res.rejected == 3
    assert frontier.universe_size() == 0


def test_within_batch_dedup(pipeline_db):
    from pipeline import frontier
    from pipeline.queue import depth
    res = frontier.admit([
        _cand("https://acme-widgets.com/a"),
        _cand("https://www.acme-widgets.com/b"),
    ])
    assert res.accepted == 1
    assert frontier.universe_size() == 1
    assert depth("crawl") == 1


def test_new_company_is_queued_with_crawl_task(pipeline_db):
    from pipeline import frontier
    from pipeline.db import session_scope
    from pipeline.models import Company, CompanyState
    from pipeline.queue import depth
    from sqlalchemy import select

    frontier.admit([_cand("https://acme-widgets.com", name="Acme Widgets")])
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "acme-widgets.com"))
        assert company is not None
        assert company.state == CompanyState.QUEUED.value
        assert company.name == "Acme Widgets"
    assert depth("crawl") == 1


def test_readmit_fresh_company_is_duplicate_no_new_task(pipeline_db):
    from pipeline import frontier
    from pipeline.queue import depth
    frontier.admit([_cand("https://acme-widgets.com")])
    res = frontier.admit([_cand("https://acme-widgets.com")])
    assert res.accepted == 0
    assert res.duplicates == 1
    assert res.refreshed == 0
    # Never crawled yet -> still fresh -> no re-queue; dedup on the crawl task.
    assert depth("crawl") == 1


def test_second_sighting_enriches_blanks_and_adds_source(pipeline_db):
    from pipeline import frontier
    from pipeline.db import session_scope
    from pipeline.models import Company
    from sqlalchemy import select

    frontier.admit([_cand("https://acme-widgets.com", source="common_crawl")])
    frontier.admit([_cand("https://acme-widgets.com", source="registry",
                          name="Acme Widgets Ltd", industry="manufacturing")])

    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "acme-widgets.com"))
        assert company.name == "Acme Widgets Ltd"       # blank filled
        assert company.industry == "manufacturing"      # blank filled
        assert set(company.sources) == {"common_crawl", "registry"}


def test_enrichment_does_not_overwrite_existing_values(pipeline_db):
    from pipeline import frontier
    from pipeline.db import session_scope
    from pipeline.models import Company
    from sqlalchemy import select

    frontier.admit([_cand("https://acme-widgets.com", name="First Name")])
    frontier.admit([_cand("https://acme-widgets.com", name="Second Name")])
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "acme-widgets.com"))
        assert company.name == "First Name"  # existing value wins


def test_universe_size_counts_distinct_companies(pipeline_db):
    from pipeline import frontier
    frontier.admit([
        _cand("https://acme-widgets.com"),
        _cand("https://www.acme-widgets.com/x"),  # same company
        _cand("https://globex.com"),
        _cand("https://initech.io"),
    ])
    assert frontier.universe_size() == 3


def test_us_only_rejects_foreign_cctld_at_admit(pipeline_db):
    from pipeline import frontier
    from pipeline.config import get_pipeline_settings
    from pipeline.queue import depth

    get_pipeline_settings().us_only = True
    res = frontier.admit([
        _cand("https://acme.de"),            # bare foreign ccTLD
        _cand("https://firm.co.uk"),         # multi-label foreign ccTLD
        _cand("https://legal.com.au"),
        _cand("https://us-firm.com"),        # neutral TLD passes
        _cand("https://cpa-firm.cpa"),       # industry gTLD passes
    ])
    assert res.rejected == 3
    assert res.accepted == 2
    assert frontier.universe_size() == 2
    # Rejected candidates never cost a crawl task.
    assert depth("crawl") == 2


def test_foreign_cctld_admitted_normally_when_us_only_off(pipeline_db):
    from pipeline import frontier
    # Default settings (us_only False): the same foreign domains are admitted.
    res = frontier.admit([
        _cand("https://acme.de"),
        _cand("https://firm.co.uk"),
        _cand("https://legal.com.au"),
    ])
    assert res.rejected == 0
    assert res.accepted == 3
    assert frontier.universe_size() == 3


def test_us_only_rejects_non_us_candidate_country(pipeline_db):
    from pipeline import frontier
    from pipeline.config import get_pipeline_settings

    get_pipeline_settings().us_only = True
    res = frontier.admit([
        _cand("https://neutral-a.com", country="GB"),          # ISO code
        _cand("https://neutral-b.com", country="Germany"),     # spelled out
        _cand("https://neutral-c.com", country="US"),          # kept
        _cand("https://neutral-d.com", country=""),            # unknown -> kept
    ])
    assert res.rejected == 2
    assert res.accepted == 2
    assert frontier.universe_size() == 2
