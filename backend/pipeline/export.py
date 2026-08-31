"""Streaming export of the company/contact universe.

Exports are read-only queries now, not a read-modify-rewrite of one giant CSV.
The rows are streamed with server-side pagination so the file size is bounded
by disk, not by RAM - a 30M-row export never loads 30M rows at once. Formula
injection is neutralised on write, as in the legacy exporter.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterator

from sqlalchemy import select

from .db import session_scope
from .frontier import country_is_us, is_foreign_cctld
from .models import Company, Contact

_COMPANY_COLUMNS = [
    "domain", "name", "website_url", "state", "industry", "city",
    "state_region", "country", "phone", "contact_count", "pages_crawled",
    "sources", "discovered_at", "crawled_at",
]
_CONTACT_COLUMNS = [
    "email", "email_type", "full_name", "first_name", "last_name",
    "job_title", "phone", "company_domain", "score", "verification",
    "flagged_low_quality", "source_url", "seen_count", "last_seen",
]


def _sanitize(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _iter_companies(chunk: int = 5000) -> Iterator[Company]:
    last_id = 0
    while True:
        with session_scope() as s:
            rows = s.scalars(
                select(Company).where(Company.id > last_id)
                .order_by(Company.id).limit(chunk)
            ).all()
        if not rows:
            return
        for row in rows:
            yield row
        last_id = rows[-1].id


def _iter_contacts(chunk: int = 5000) -> Iterator[Contact]:
    last_id = 0
    while True:
        with session_scope() as s:
            rows = s.scalars(
                select(Contact).where(Contact.id > last_id)
                .order_by(Contact.id).limit(chunk)
            ).all()
        if not rows:
            return
        for row in rows:
            yield row
        last_id = rows[-1].id


def _company_is_us(company) -> bool:
    """A company counts as US when its published country normalises to US, or -
    absent any country - it sits on a TLD that is not a foreign ccTLD (plausibly
    US on a neutral TLD). A present non-US country never qualifies.
    """
    country = (company.country or "").strip()
    if country:
        return country_is_us(country)
    return not is_foreign_cctld(company.domain or "")


def _us_domains() -> set[str]:
    """Registrable domains of every US-qualifying company, for contact scoping."""
    return {c.domain for c in _iter_companies() if _company_is_us(c)}


def export_companies(path: str, us_only: bool = False) -> int:
    out = Path(path)
    n = 0
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_COMPANY_COLUMNS)
        for c in _iter_companies():
            if us_only and not _company_is_us(c):
                continue
            writer.writerow([_sanitize(getattr(c, col)) for col in _COMPANY_COLUMNS])
            n += 1
    return n


def export_contacts(path: str, us_only: bool = False) -> int:
    out = Path(path)
    # A contact is included iff its company qualifies as US.
    allowed = _us_domains() if us_only else None
    n = 0
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_CONTACT_COLUMNS)
        for c in _iter_contacts():
            if allowed is not None and c.company_domain not in allowed:
                continue
            writer.writerow([_sanitize(getattr(c, col)) for col in _CONTACT_COLUMNS])
            n += 1
    return n
