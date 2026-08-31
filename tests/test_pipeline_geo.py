"""US-only precision mode: ccTLD/country helpers, crawl geography, export, split."""

from __future__ import annotations

import csv
from types import SimpleNamespace

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)


# --- pure helpers ----------------------------------------------------------

def test_is_foreign_cctld_bare_and_multilabel():
    from pipeline.frontier import is_foreign_cctld
    assert is_foreign_cctld("acme.de")
    assert is_foreign_cctld("firm.co.uk")
    assert is_foreign_cctld("legal.com.au")
    assert is_foreign_cctld("shop.co.za")
    # Neutral TLDs and industry gTLDs are not foreign.
    assert not is_foreign_cctld("acme.com")
    assert not is_foreign_cctld("acme.us")
    assert not is_foreign_cctld("acme.org")
    assert not is_foreign_cctld("firm.cpa")
    assert not is_foreign_cctld("widgets.co")   # .co is US-neutral, not blocked


def test_country_helpers():
    from pipeline.frontier import country_is_foreign, country_is_us
    assert country_is_us("US") and country_is_us("United States") and country_is_us("usa")
    assert not country_is_us("") and not country_is_us("GB")
    assert country_is_foreign("GB") and country_is_foreign("Germany")
    # Blank and unrecognisable text are not "foreign".
    assert not country_is_foreign("") and not country_is_foreign("US")
    assert not country_is_foreign("Freedonia")


# --- crawl geography (step 3) ---------------------------------------------

def test_best_geo_prefers_lead_with_country():
    from pipeline.crawler_worker import _best_geo
    leads = [
        SimpleNamespace(city="", state="", country=""),
        SimpleNamespace(city="Austin", state="TX", country=""),
        SimpleNamespace(city="Chicago", state="IL", country="US"),
    ]
    assert _best_geo(leads) == {"city": "Chicago", "state_region": "IL", "country": "US"}


def test_best_geo_falls_back_to_city_state():
    from pipeline.crawler_worker import _best_geo
    leads = [SimpleNamespace(city="", state="", country=""),
             SimpleNamespace(city="Austin", state="TX", country="")]
    assert _best_geo(leads) == {"city": "Austin", "state_region": "TX", "country": ""}
    assert _best_geo([]) == {"city": "", "state_region": "", "country": ""}


def test_update_company_populates_blank_geography(pipeline_db):
    from pipeline import frontier
    from pipeline.crawler_worker import _update_company
    from pipeline.db import session_scope
    from pipeline.models import Company
    from app.constants import DomainStatus
    from sqlalchemy import select

    frontier.admit([frontier.Candidate(url="https://acme.com", source="t")])
    result = SimpleNamespace(pages_fetched=2, company_name="Acme",
                             status=DomainStatus.CRAWLED, error="")
    _update_company("acme.com", result, 1,
                    {"city": "Denver", "state_region": "CO", "country": "US"})
    with session_scope() as s:
        c = s.scalar(select(Company).where(Company.domain == "acme.com"))
        assert (c.city, c.state_region, c.country) == ("Denver", "CO", "US")


def test_update_company_does_not_overwrite_nonblank_with_blank(pipeline_db):
    from pipeline import frontier
    from pipeline.crawler_worker import _update_company
    from pipeline.db import session_scope
    from pipeline.models import Company
    from app.constants import DomainStatus
    from sqlalchemy import select

    # Discovery already knew the city/country; the crawl only knows the state.
    frontier.admit([frontier.Candidate(url="https://acme.com", source="t",
                                       city="Boston", country="US")])
    result = SimpleNamespace(pages_fetched=1, company_name="",
                             status=DomainStatus.CRAWLED, error="")
    _update_company("acme.com", result, 0,
                    {"city": "", "state_region": "MA", "country": ""})
    with session_scope() as s:
        c = s.scalar(select(Company).where(Company.domain == "acme.com"))
        assert c.city == "Boston"          # non-blank preserved
        assert c.country == "US"           # non-blank preserved
        assert c.state_region == "MA"      # blank filled from the crawl


# --- export US filter (step 4) --------------------------------------------

def _seed_companies(pdb):
    """Four companies spanning the US/foreign matrix, each with one contact."""
    from pipeline import frontier, quality
    frontier.admit([
        frontier.Candidate(url="https://us-firm.com", source="t", country="US"),
        frontier.Candidate(url="https://neutral.com", source="t"),   # blank + neutral TLD
        frontier.Candidate(url="https://foreign.de", source="t"),    # foreign ccTLD
        frontier.Candidate(url="https://labelled.com", source="t", country="GB"),
    ])
    for dom in ("us-firm.com", "neutral.com", "foreign.de", "labelled.com"):
        quality.ingest_bundle({"domain": dom, "company_name": "", "leads": [
            {"email": f"a@{dom}", "email_type": "PERSONAL_BUSINESS", "first_name": "",
             "last_name": "", "full_name": "", "job_title": "", "phone": "",
             "score": 50, "score_reasons": [], "source_url": f"https://{dom}/x",
             "extraction_method": "mailto"},
        ]})


def test_export_companies_us_only_filters(pipeline_db, tmp_path):
    from pipeline import export
    _seed_companies(pipeline_db)

    out_all = tmp_path / "all.csv"
    assert export.export_companies(str(out_all)) == 4          # default unchanged

    out_us = tmp_path / "us.csv"
    n = export.export_companies(str(out_us), us_only=True)
    assert n == 2                                              # US + blank-on-neutral
    rows = list(csv.reader(out_us.open(encoding="utf-8-sig")))
    domains = {r[0] for r in rows[1:]}
    assert domains == {"us-firm.com", "neutral.com"}
    assert "foreign.de" not in domains and "labelled.com" not in domains


def test_export_contacts_us_only_scopes_by_company(pipeline_db, tmp_path):
    from pipeline import export
    _seed_companies(pipeline_db)

    out_all = tmp_path / "all.csv"
    assert export.export_contacts(str(out_all)) == 4           # default unchanged

    out_us = tmp_path / "us.csv"
    assert export.export_contacts(str(out_us), us_only=True) == 2
    rows = list(csv.reader(out_us.open(encoding="utf-8-sig")))
    dom_col = export._CONTACT_COLUMNS.index("company_domain")
    domains = {r[dom_col] for r in rows[1:]}
    assert domains == {"us-firm.com", "neutral.com"}


# --- metrics country split (step 5) ---------------------------------------

def test_metrics_companies_by_country_split(pipeline_db):
    from pipeline import metrics
    _seed_companies(pipeline_db)
    snap = metrics.snapshot()
    assert "companies_by_country" in snap
    # US-published companies are counted out; GB is not, blank is not.
    assert snap["us_companies"] == 1
    assert snap["companies_by_country"].get("US") == 1
    assert snap["companies_by_country"].get("GB") == 1
    # Pre-existing keys the e2e test relies on are still present.
    assert "unique_companies" in snap and "queues" in snap
