"""Persisted CSV exports: one file per run, plus an accumulating master file.

Two products:

* **Run CSV** - the leads from one job, written to ``exports/`` with a
  descriptive name (``RPO_New_York_City_2026-08-21.csv``) so it survives the
  process and can be downloaded again later.
* **Master CSV** - every unique lead ever generated, merged across runs. This
  is the file that grows as RPO is processed over several sessions.

Deduplication follows the priority the business asked for:

1. normalised email
2. email + company domain
3. contact name + company domain

Two different people at one company stay two rows. That is the point of the
tool, so the company key is never used on its own.

Nothing here invents data: every value is copied from a stored lead, and an
unknown field is written blank.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models.job import LeadJob
from ..models.lead import Lead
from ..scraper.validators import registrable_domain

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent
EXPORT_DIR = BACKEND_ROOT.parent / "exports"
MASTER_NAME = "master_leads.csv"

#: (csv header, lead attribute). Order is the order a marketer reads them in.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("Full Name", "full_name"),
    ("First Name", "first_name"),
    ("Last Name", "last_name"),
    ("Job Title", "job_title"),
    ("Company Name", "company_name"),
    ("Company Domain", "company_domain"),
    ("Email", "email"),
    ("Phone", "phone"),
    ("Location", "_location"),
    ("City", "city"),
    ("State/Province", "state"),
    ("Country", "country"),
    # The search side, kept beside the company's own location rather than
    # written over it, so a marketer can see when the two disagree.
    ("Searched City", "search_city"),
    ("Searched State", "search_state"),
    ("Searched Country", "search_country"),
    ("Area Match", "_area_match"),
    ("Geo Tier", "_geo_tier"),
    ("Geographic Confidence", "_geo_confidence"),
    ("Geo Matched On", "geo_matched_on"),
    ("Geo Source URL", "geo_source_url"),
    ("Industry", "industry"),
    ("Vertical", "_vertical"),
    ("Source", "_source"),
    ("Source URL", "source_url"),
    ("Company Website", "website"),
    ("Contact/Profile URL", "_contact_url"),
    ("Email Verification Status", "_email_status"),
    ("Lead Score", "lead_score"),
    ("Crawled At", "_crawled_at"),
)

#: Query text -> vertical label, for the Vertical column and the filename.
VERTICAL_BY_INDUSTRY = {
    "legal": "LPO",
    "recruitment": "RPO",
    "accounting": "Accounting",
    "finance": "Finance",
    "healthcare": "Healthcare",
    "marketing": "Marketing",
    "technology": "Technology",
    "consulting": "Consulting",
}


@dataclass
class ExportResult:
    path: Path
    rows: int
    added: int = 0          # master only: rows new in this merge
    skipped: int = 0        # master only: rows already present
    filename: str = ""


# ---------------------------------------------------------------------------
# field derivation
# ---------------------------------------------------------------------------

def _location(lead: Lead) -> str:
    """The company's own location. Blank when it published none.

    Deliberately not backfilled from the search query: a blank cell is honest,
    and "New York City, GB" - which this column used to produce - is not.
    """
    return ", ".join(p for p in (lead.city, lead.state, lead.country) if p)


def _area_match(lead: Lead) -> str:
    """IN_AREA / OUT_OF_AREA / UNKNOWN against the searched location."""
    return getattr(lead, "area_match", "") or "UNKNOWN"


def _geo_tier(lead: Lead) -> str:
    """EXACT_CITY / METRO_AREA / STATE / COUNTRY / UNKNOWN / OUT_OF_AREA."""
    return getattr(lead, "geo_tier", "") or "UNKNOWN"


def _geo_confidence(lead: Lead) -> str:
    """Which public surface the location came from, not how sure we feel.

    ``unknown`` means the company published no location we could read - it is
    not a hedge about a location we did read.
    """
    return getattr(lead, "geo_confidence", "") or "unknown"


def _email_status(lead: Lead) -> str:
    """How the address was obtained. Never a deliverability claim.

    Everything here was read from a public page; this column says *how*, so a
    marketer can judge confidence without us pretending to have verified an
    inbox we never contacted.
    """
    if getattr(lead, "is_inferred_email", False):
        return "inferred_unverified"
    method = (lead.extraction_method or "").lower()
    if method in ("mailto", "json_ld", "microdata"):
        return "extracted_structured"
    if method:
        return "extracted_public"
    return ""


def _vertical(lead: Lead, job: LeadJob | None) -> str:
    industry = (lead.industry or "").lower()
    if industry in VERTICAL_BY_INDUSTRY:
        return VERTICAL_BY_INDUSTRY[industry]
    if job is not None:
        intent = job.search_intent or {}
        return VERTICAL_BY_INDUSTRY.get((intent.get("industry") or "").lower(), "")
    return ""


def _derive(lead: Lead, job: LeadJob | None) -> dict:
    values = {
        "_location": _location(lead),
        "_area_match": _area_match(lead),
        "_geo_tier": _geo_tier(lead),
        "_geo_confidence": _geo_confidence(lead),
        "_vertical": _vertical(lead, job),
        "_source": lead.source_domain or registrable_domain(lead.source_url or ""),
        "_contact_url": lead.profile_page_url or lead.contact_page_url or "",
        "_email_status": _email_status(lead),
        "_crawled_at": lead.extraction_timestamp or (
            lead.created_at.isoformat() if lead.created_at else ""
        ),
    }
    row = {}
    for header, attribute in COLUMNS:
        if attribute.startswith("_"):
            row[header] = values.get(attribute, "")
        else:
            value = getattr(lead, attribute, "")
            row[header] = "" if value is None else str(value)
    return row


# ---------------------------------------------------------------------------
# dedupe keys
# ---------------------------------------------------------------------------

def dedupe_keys(row: dict) -> list[str]:
    """Identity keys, in the required priority order.

    A row matching an existing row on ANY key is a duplicate. Company name and
    domain alone are deliberately absent - colleagues must survive as separate
    leads.
    """
    email = (row.get("Email") or "").strip().lower()
    domain = (row.get("Company Domain") or "").strip().lower()
    name = re.sub(r"[^a-z]", "", (row.get("Full Name") or "").lower())

    keys: list[str] = []
    if email:
        keys.append(f"e:{email}")                 # 1. normalised email
        if domain:
            keys.append(f"ed:{email}|{domain}")   # 2. email + domain
    if name and domain and len(name) > 4:
        keys.append(f"nd:{name}|{domain}")        # 3. name + domain
    return keys


#: "+44 20 ..." and "-" separated numbers are data, not formulas. Escaping them
#: puts a stray apostrophe in front of every international phone number, which
#: then breaks imports into email tools.
_PHONE_LIKE = re.compile(r"^[+\-]?[\d\s().\-]{6,}(?:\s*(?:ext|x|extension)\.?\s*\d{1,6})?$", re.I)


def _sanitize(value: str) -> str:
    """Neutralise spreadsheet formula injection without mangling phone numbers."""
    value = "" if value is None else str(value)
    if value[:1] not in ("=", "+", "-", "@"):
        return value
    if _PHONE_LIKE.match(value):
        return value
    return "'" + value


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    headers = [h for h, _ in COLUMNS]
    # utf-8-sig so Excel on Windows reads accented names correctly.
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({h: _sanitize(row.get(h, "")) for h in headers})


def _read(path: Path) -> list[dict]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


# ---------------------------------------------------------------------------
# naming
# ---------------------------------------------------------------------------

def run_filename(job: LeadJob) -> str:
    """RPO_New_York_City_2026-08-21.csv"""
    intent = job.search_intent or {}
    vertical = VERTICAL_BY_INDUSTRY.get((intent.get("industry") or "").lower(), "Leads")
    place = intent.get("city") or intent.get("state") or intent.get("country") or ""
    stamp = (job.created_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    parts = [vertical]
    if place:
        parts.append(re.sub(r"[^A-Za-z0-9]+", "_", str(place).title()).strip("_"))
    parts.append(stamp)
    return "_".join(p for p in parts if p) + ".csv"


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def rows_for_job(session: Session, job: LeadJob) -> list[dict]:
    leads = session.execute(
        select(Lead).where(Lead.job_id == job.id).order_by(Lead.lead_score.desc())
    ).scalars().all()
    return [_derive(lead, job) for lead in leads]


def export_run(session: Session, job: LeadJob, *, directory: Path | None = None) -> ExportResult:
    """Write this run's leads to a named CSV on disk."""
    rows = rows_for_job(session, job)
    target = (directory or EXPORT_DIR) / run_filename(job)
    _write(target, rows)
    logger.info("run export job_id=%s rows=%d path=%s", job.job_id, len(rows), target)
    return ExportResult(path=target, rows=len(rows), filename=target.name)


def merge_into_master(
    session: Session, job: LeadJob | None = None, *, directory: Path | None = None
) -> ExportResult:
    """Merge leads into the accumulating master CSV, globally deduplicated.

    With a job, only that run is merged; without one, every lead in the
    database is reconciled into the master file.
    """
    target = (directory or EXPORT_DIR) / MASTER_NAME
    existing = _read(target)

    seen: set[str] = set()
    merged: list[dict] = []
    for row in existing:
        keys = dedupe_keys(row)
        if any(k in seen for k in keys):
            continue
        seen.update(keys)
        merged.append(row)

    if job is not None:
        incoming = rows_for_job(session, job)
    else:
        jobs = {j.id: j for j in session.execute(select(LeadJob)).scalars().all()}
        leads = session.execute(
            select(Lead).order_by(Lead.lead_score.desc())
        ).scalars().all()
        incoming = [_derive(lead, jobs.get(lead.job_id)) for lead in leads]

    added = skipped = 0
    for row in incoming:
        keys = dedupe_keys(row)
        if not keys or any(k in seen for k in keys):
            skipped += 1
            continue
        seen.update(keys)
        merged.append(row)
        added += 1

    _write(target, merged)
    logger.info("master export rows=%d added=%d skipped=%d path=%s",
                len(merged), added, skipped, target)
    return ExportResult(path=target, rows=len(merged), added=added,
                        skipped=skipped, filename=target.name)


def master_csv_bytes(*, directory: Path | None = None) -> tuple[bytes, str]:
    target = (directory or EXPORT_DIR) / MASTER_NAME
    if not target.exists():
        buffer = io.StringIO()
        csv.writer(buffer).writerow([h for h, _ in COLUMNS])
        return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8"), MASTER_NAME
    return target.read_bytes(), MASTER_NAME


def master_stats(*, directory: Path | None = None) -> dict:
    target = (directory or EXPORT_DIR) / MASTER_NAME
    rows = _read(target)
    return {
        "exists": target.exists(),
        "path": str(target),
        "filename": MASTER_NAME,
        "rows": len(rows),
        "unique_emails": len({(r.get("Email") or "").lower() for r in rows if r.get("Email")}),
        "companies": len({(r.get("Company Domain") or "").lower() for r in rows if r.get("Company Domain")}),
    }
