"""Quality stage: enforce global uniqueness, verify, enrich, store.

Consumes a ``quality`` task (one crawled company's leads) and folds it into the
``contacts`` table. Uniqueness is the ``contacts.email`` constraint:

* a new email is inserted;
* a seen email is *enriched* - a real name beats a blank one, the higher score
  wins, provenance and seen-count accumulate - never skipped and never
  duplicated (the legacy master-CSV merge silently dropped the richer copy);
* a lost insert race collapses to the same enrich path.

Low-score contacts are stored with ``flagged_low_quality=1`` rather than
dropped: at fleet scale, throwing away crawled data you paid for is the wrong
default. Filtering is the reader's decision downstream.

Optional MX verification records whether the email's domain can receive mail
(``MX_OK`` / ``MX_FAIL``) - still not a deliverability promise, but a far
stronger signal than syntax alone, and the thing an email platform will check
anyway.
"""

from __future__ import annotations

import logging
import unicodedata

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .config import get_pipeline_settings
from .db import session_scope
from .dns_verify import verify_mx
from .models import Company, Contact, SourceStat, utcnow

logger = logging.getLogger("pipeline.quality")


def normalize_email(email: str) -> str:
    """Canonical email key: NFC, lowercased, trimmed. One address, one row."""
    return unicodedata.normalize("NFC", (email or "").strip().lower())


def ingest_bundle(bundle: dict) -> dict:
    """Fold one crawled company's leads into the contacts table."""
    psettings = get_pipeline_settings()
    domain = bundle.get("domain", "")
    leads = bundle.get("leads", [])
    company_id = _company_id(domain)

    stored, enriched = 0, 0
    for lead in leads:
        email = normalize_email(lead.get("email", ""))
        if not email:
            continue
        verification = "SYNTAX"
        if psettings.verify_mx:
            verification = "MX_OK" if verify_mx(email.split("@")[-1]) else "MX_FAIL"
        outcome = _upsert_contact(email, lead, domain, company_id,
                                  verification, psettings.min_contact_score)
        if outcome == "stored":
            stored += 1
        elif outcome == "enriched":
            enriched += 1

    _bump_company_contacts(domain, stored)
    _bump_source_yield(bundle.get("company_name", ""), domain, stored)
    return {"domain": domain, "stored": stored, "enriched": enriched}


def _upsert_contact(email, lead, domain, company_id, verification, min_score) -> str:
    flagged = 1 if lead.get("score", 0) < min_score else 0
    with session_scope() as s:
        existing = s.scalar(select(Contact).where(Contact.email == email))
        if existing is None:
            contact = Contact(
                email=email,
                email_type=lead.get("email_type", ""),
                company_id=company_id,
                company_domain=domain,
                first_name=lead.get("first_name", ""),
                last_name=lead.get("last_name", ""),
                full_name=lead.get("full_name", ""),
                job_title=lead.get("job_title", ""),
                phone=lead.get("phone", ""),
                score=lead.get("score", 0),
                score_reasons=lead.get("score_reasons", []),
                verification=verification,
                flagged_low_quality=flagged,
                source_url=lead.get("source_url", ""),
                extraction_method=lead.get("extraction_method", ""),
            )
            s.add(contact)
            try:
                s.flush()
            except IntegrityError:
                s.rollback()
                return _enrich_contact(email, lead, verification, min_score)
            return "stored"
    return _enrich_contact(email, lead, verification, min_score)


def _enrich_contact(email, lead, verification, min_score) -> str:
    """Merge a fresh sighting into an existing contact. Richer fields win."""
    with session_scope() as s:
        contact = s.scalar(select(Contact).where(Contact.email == email))
        if contact is None:
            return "skipped"
        if not contact.full_name and lead.get("full_name"):
            contact.full_name = lead["full_name"]
            contact.first_name = lead.get("first_name", contact.first_name)
            contact.last_name = lead.get("last_name", contact.last_name)
        if not contact.job_title and lead.get("job_title"):
            contact.job_title = lead["job_title"]
        if not contact.phone and lead.get("phone"):
            contact.phone = lead["phone"]
        if lead.get("score", 0) > contact.score:
            contact.score = lead["score"]
            contact.score_reasons = lead.get("score_reasons", contact.score_reasons)
            contact.flagged_low_quality = 1 if lead["score"] < min_score else 0
        if verification != "SYNTAX":
            contact.verification = verification
        contact.seen_count = (contact.seen_count or 1) + 1
        contact.last_seen = utcnow()
    return "enriched"


def _company_id(domain: str) -> int:
    with session_scope() as s:
        cid = s.scalar(select(Company.id).where(Company.domain == domain))
        return int(cid or 0)


def _bump_company_contacts(domain: str, stored: int) -> None:
    if not domain:
        return
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == domain))
        if company is not None:
            company.contact_count = (company.contact_count or 0) + stored


def _bump_source_yield(_name: str, domain: str, stored: int) -> None:
    """Credit contact yield to every source that discovered this company."""
    if not stored:
        return
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == domain))
        if company is None or not company.sources:
            return
        for source in company.sources:
            row = s.scalar(select(SourceStat).where(SourceStat.source == source))
            if row is None:
                row = SourceStat(source=source, candidates_emitted=0, accepted=0,
                                 rejected=0, contacts_yielded=0)
                s.add(row)
            row.contacts_yielded = (row.contacts_yielded or 0) + stored
