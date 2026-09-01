"""Quality stage: uniqueness, enrichment, normalization, flagging, counters."""

from __future__ import annotations

import unicodedata

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)


def _lead(email, **kw):
    base = {
        "email": email,
        "email_type": kw.get("email_type", "PERSONAL_BUSINESS"),
        "first_name": kw.get("first_name", ""),
        "last_name": kw.get("last_name", ""),
        "full_name": kw.get("full_name", ""),
        "job_title": kw.get("job_title", ""),
        "phone": kw.get("phone", ""),
        "score": kw.get("score", 0),
        "score_reasons": kw.get("score_reasons", []),
        "source_url": kw.get("source_url", "https://acme.com/team"),
        "extraction_method": kw.get("extraction_method", "mailto"),
    }
    return base


def _bundle(domain, leads, company_name=""):
    return {"domain": domain, "company_name": company_name, "leads": leads}


def _make_company(domain, source="test"):
    from pipeline import frontier
    frontier.admit([frontier.Candidate(url=f"https://{domain}", source=source)])


def test_normalize_email_nfc_and_lowercase(pipeline_db):
    from pipeline.quality import normalize_email
    assert normalize_email("  John.Smith@Acme.COM ") == "john.smith@acme.com"
    # NFC: decomposed and precomposed forms collapse to one key.
    precomposed = unicodedata.normalize("NFC", "jose@acme.com".replace("e", "é", 1))
    decomposed = unicodedata.normalize("NFD", precomposed)
    assert decomposed != precomposed  # genuinely different byte sequences
    assert normalize_email(decomposed) == normalize_email(precomposed)
    assert normalize_email(precomposed) == unicodedata.normalize("NFC", precomposed)


def test_ingest_inserts_new_contact(pipeline_db):
    from pipeline import quality
    from pipeline.db import session_scope
    from pipeline.models import Contact
    from sqlalchemy import select

    res = quality.ingest_bundle(_bundle("acme.com", [
        _lead("jane.doe@acme.com", full_name="Jane Doe", first_name="Jane",
              last_name="Doe", job_title="CTO", score=80),
    ]))
    assert res == {"domain": "acme.com", "stored": 1, "enriched": 0}
    with session_scope() as s:
        contact = s.scalar(select(Contact).where(Contact.email == "jane.doe@acme.com"))
        assert contact is not None
        assert contact.full_name == "Jane Doe"
        assert contact.seen_count == 1


def test_reingest_enriches_not_duplicates(pipeline_db):
    from pipeline import quality
    from pipeline.db import session_scope
    from pipeline.models import Contact
    from sqlalchemy import func, select

    # First sighting: blank name, low score.
    quality.ingest_bundle(_bundle("acme.com", [
        _lead("j@acme.com", full_name="", score=10),
    ]))
    with session_scope() as s:
        first_seen_ts = s.scalar(select(Contact.last_seen).where(Contact.email == "j@acme.com"))

    # Second sighting: real name, higher score.
    res = quality.ingest_bundle(_bundle("acme.com", [
        _lead("j@acme.com", full_name="Jamie Roe", first_name="Jamie",
              last_name="Roe", job_title="CEO", score=90),
    ]))
    assert res["stored"] == 0
    assert res["enriched"] == 1

    with session_scope() as s:
        total = s.scalar(select(func.count()).select_from(Contact).where(Contact.email == "j@acme.com"))
        assert total == 1  # never duplicated
        contact = s.scalar(select(Contact).where(Contact.email == "j@acme.com"))
        assert contact.full_name == "Jamie Roe"   # blank filled
        assert contact.job_title == "CEO"
        assert contact.score == 90                 # higher score wins
        assert contact.seen_count == 2             # accumulated
        assert contact.last_seen >= first_seen_ts  # refreshed


def test_higher_score_wins_lower_score_ignored(pipeline_db):
    from pipeline import quality
    from pipeline.db import session_scope
    from pipeline.models import Contact
    from sqlalchemy import select

    quality.ingest_bundle(_bundle("acme.com", [_lead("k@acme.com", score=70)]))
    quality.ingest_bundle(_bundle("acme.com", [_lead("k@acme.com", score=20)]))
    with session_scope() as s:
        contact = s.scalar(select(Contact).where(Contact.email == "k@acme.com"))
        assert contact.score == 70  # a lower later sighting never demotes


def test_low_score_stored_flagged_when_min_raised(pipeline_db):
    from pipeline import quality
    from pipeline.config import get_pipeline_settings
    from pipeline.db import session_scope
    from pipeline.models import Contact
    from sqlalchemy import select

    # Default behaviour: min_contact_score == 0, so score 0 is NOT flagged.
    quality.ingest_bundle(_bundle("acme.com", [_lead("ok@acme.com", score=0)]))
    with session_scope() as s:
        assert s.scalar(select(Contact.flagged_low_quality).where(Contact.email == "ok@acme.com")) == 0

    # Raise the gate: a below-threshold contact is stored, flagged, never dropped.
    settings = get_pipeline_settings()
    settings.min_contact_score = 50
    quality.ingest_bundle(_bundle("acme.com", [_lead("low@acme.com", score=10)]))
    with session_scope() as s:
        contact = s.scalar(select(Contact).where(Contact.email == "low@acme.com"))
        assert contact is not None            # kept, not dropped
        assert contact.flagged_low_quality == 1


def test_company_contact_count_bumps(pipeline_db):
    from pipeline import quality
    from pipeline.db import session_scope
    from pipeline.models import Company
    from sqlalchemy import select

    _make_company("acme.com")
    quality.ingest_bundle(_bundle("acme.com", [
        _lead("a@acme.com", score=50),
        _lead("b@acme.com", score=50),
    ]))
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "acme.com"))
        assert company.contact_count == 2

    # A second bundle keeps accumulating, and enrich (not store) does not bump.
    quality.ingest_bundle(_bundle("acme.com", [
        _lead("a@acme.com", score=60),   # enrich, no new store
        _lead("c@acme.com", score=50),   # new store
    ]))
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == "acme.com"))
        assert company.contact_count == 3


def test_unicode_case_folding_collapses_to_one_row(pipeline_db):
    from pipeline import quality
    from pipeline.db import session_scope
    from pipeline.models import Contact
    from sqlalchemy import func, select

    quality.ingest_bundle(_bundle("acme.com", [_lead("JOSÉ@ACME.com", full_name="José", score=40)]))
    res = quality.ingest_bundle(_bundle("acme.com", [_lead("josé@acme.com", score=40)]))
    assert res["enriched"] == 1  # same address, different casing
    with session_scope() as s:
        total = s.scalar(select(func.count()).select_from(Contact))
        assert total == 1


def test_blank_email_is_skipped(pipeline_db):
    from pipeline import quality
    res = quality.ingest_bundle(_bundle("acme.com", [_lead("", score=50), _lead("   ", score=50)]))
    assert res["stored"] == 0
    assert res["enriched"] == 0
