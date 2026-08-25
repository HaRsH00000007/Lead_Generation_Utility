"""Read-only aggregates for the admin dashboard.

Everything here is a query over what the pipeline already stored - nothing in
this module writes, and nothing it returns is derived from anything other than
rows in the database. The dashboard is a window onto the system, not a second
source of truth.

Two views:

* :func:`system_stats` - one row of numbers for the whole installation.
* :func:`domain_cards` - one card per company domain, carrying the addresses
  actually harvested from that domain so far. A card grows while a crawl is
  running, which is what makes the dashboard live.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.orm import Session

from ..constants import DomainStatus, EmailType, JobStatus
from ..models.job import DiscoveredDomain, LeadJob
from ..models.lead import Lead
from . import divisions as divisions_module

logger = logging.getLogger(__name__)

#: How many addresses a card carries. The card shows a preview, not the whole
#: mailbox - the lead table is where you go for everything.
CARD_EMAIL_LIMIT = 8
#: Hard ceiling on cards per request, so a huge database cannot be asked for in
#: one gulp.
MAX_CARDS = 200


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat them as the UTC they are."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str:
    stamped = _as_utc(value)
    return stamped.isoformat() if stamped else ""


# ---------------------------------------------------------------------------
# system-wide statistics
# ---------------------------------------------------------------------------

def system_stats(session: Session) -> dict:
    """Every headline number for the installation, in one query set."""
    now = _utc_now()

    # --- jobs -------------------------------------------------------------
    job_counts = dict(
        session.execute(
            select(LeadJob.status, func.count(LeadJob.id)).group_by(LeadJob.status)
        ).all()
    )
    running = job_counts.get(JobStatus.RUNNING.value, 0) + job_counts.get(JobStatus.PENDING.value, 0)

    totals = session.execute(
        select(
            func.count(LeadJob.id),
            func.coalesce(func.sum(LeadJob.pages_crawled), 0),
            func.coalesce(func.sum(LeadJob.emails_found), 0),
            func.coalesce(func.sum(LeadJob.domains_crawled), 0),
            func.coalesce(func.sum(LeadJob.runtime_seconds), 0.0),
        )
    ).one()

    # --- leads ------------------------------------------------------------
    lead_totals = session.execute(
        select(
            func.count(Lead.id),
            func.count(func.distinct(func.lower(Lead.email))),
            func.count(func.distinct(Lead.company_domain)),
            func.sum(case((func.trim(Lead.full_name) != "", 1), else_=0)),
            func.sum(case((Lead.email_type == EmailType.ROLE.value, 1), else_=0)),
            func.sum(case((func.trim(Lead.phone) != "", 1), else_=0)),
            func.avg(Lead.lead_score),
        )
    ).one()

    # --- domains ----------------------------------------------------------
    domain_counts = dict(
        session.execute(
            select(DiscoveredDomain.status, func.count(DiscoveredDomain.id))
            .group_by(DiscoveredDomain.status)
        ).all()
    )
    distinct_domains = session.execute(
        select(func.count(func.distinct(DiscoveredDomain.domain)))
    ).scalar_one()

    # --- freshness --------------------------------------------------------
    last_lead_at = session.execute(select(func.max(Lead.created_at))).scalar_one_or_none()
    hour_ago = now - timedelta(hours=1)
    day_ago = now - timedelta(days=1)
    leads_last_hour = session.execute(
        select(func.count(Lead.id)).where(Lead.created_at >= hour_ago)
    ).scalar_one()
    leads_last_day = session.execute(
        select(func.count(Lead.id)).where(Lead.created_at >= day_ago)
    ).scalar_one()

    # --- breakdowns -------------------------------------------------------
    verticals = [
        {"name": name or "unclassified", "leads": count}
        for name, count in session.execute(
            select(Lead.industry, func.count(Lead.id))
            .group_by(Lead.industry)
            .order_by(func.count(Lead.id).desc())
            .limit(12)
        ).all()
    ]
    sources = [
        {"name": name or "direct URL", "leads": count}
        for name, count in session.execute(
            select(Lead.source_name, func.count(Lead.id))
            .group_by(Lead.source_name)
            .order_by(func.count(Lead.id).desc())
            .limit(10)
        ).all()
    ]
    geo = dict(
        session.execute(
            select(Lead.area_match, func.count(Lead.id)).group_by(Lead.area_match)
        ).all()
    )

    lead_count = lead_totals[0] or 0
    return {
        "generated_at": _iso(now),
        "jobs": {
            "total": totals[0] or 0,
            "by_status": {str(k): v for k, v in job_counts.items()},
            "active": running,
            "runtime_seconds": round(float(totals[4] or 0.0), 1),
        },
        "leads": {
            "total": lead_count,
            "unique_emails": lead_totals[1] or 0,
            "companies": lead_totals[2] or 0,
            "named_contacts": int(lead_totals[3] or 0),
            "role_emails": int(lead_totals[4] or 0),
            "with_phone": int(lead_totals[5] or 0),
            "average_score": round(float(lead_totals[6] or 0.0), 1),
            "last_hour": leads_last_hour,
            "last_24h": leads_last_day,
            "last_lead_at": _iso(last_lead_at),
        },
        "crawl": {
            "pages_crawled": int(totals[1] or 0),
            "emails_found": int(totals[2] or 0),
            "domains_crawled": int(totals[3] or 0),
            "domains_discovered": distinct_domains,
            "domains_by_status": {str(k): v for k, v in domain_counts.items()},
        },
        "verticals": verticals,
        "sources": sources,
        "geography": {
            "in_area": geo.get("IN_AREA", 0),
            "out_of_area": geo.get("OUT_OF_AREA", 0),
            "unknown": geo.get("UNKNOWN", 0) + geo.get(None, 0),
        },
    }


# ---------------------------------------------------------------------------
# per-domain cards
# ---------------------------------------------------------------------------

SORTS = {
    "leads": "lead count, most first",
    "recent": "most recently harvested first",
    "domain": "alphabetical",
    "score": "best average lead score first",
}


def domain_cards(
    session: Session,
    *,
    limit: int = 24,
    offset: int = 0,
    search: str = "",
    industry: str = "",
    sort: str = "leads",
    job_id: str = "",
) -> dict:
    """One card per company domain that has produced at least one address.

    A domain with no addresses is not a card: the dashboard is about what was
    actually harvested, and an empty card would imply a company we know
    something about when we do not.
    """
    limit = max(1, min(limit, MAX_CARDS))
    offset = max(0, offset)

    grouped = (
        select(
            Lead.company_domain.label("domain"),
            func.count(Lead.id).label("leads"),
            func.count(func.distinct(func.lower(Lead.email))).label("unique_emails"),
            func.sum(case((func.trim(Lead.full_name) != "", 1), else_=0)).label("named"),
            func.sum(case((Lead.email_type == EmailType.ROLE.value, 1), else_=0)).label("role"),
            func.max(Lead.created_at).label("last_seen"),
            func.avg(Lead.lead_score).label("avg_score"),
            func.max(Lead.company_name).label("company_name"),
            func.max(Lead.industry).label("industry"),
            func.max(Lead.website).label("website"),
            func.max(Lead.city).label("city"),
            func.max(Lead.country).label("country"),
            func.max(Lead.source_name).label("source_name"),
            func.max(Lead.area_match).label("area_match"),
        )
        .where(Lead.company_domain != "")
        .group_by(Lead.company_domain)
    )

    if search:
        needle = f"%{search.strip().lower()}%"
        grouped = grouped.where(
            or_(
                func.lower(Lead.company_domain).like(needle),
                func.lower(Lead.company_name).like(needle),
                func.lower(Lead.email).like(needle),
            )
        )
    if industry:
        grouped = grouped.where(func.lower(Lead.industry) == industry.strip().lower())
    if job_id:
        job_pk = session.execute(
            select(LeadJob.id).where(LeadJob.job_id == job_id)
        ).scalar_one_or_none()
        # An unknown job id must return nothing rather than everything.
        grouped = grouped.where(Lead.job_id == (job_pk if job_pk is not None else -1))

    sub = grouped.subquery()
    order = {
        "leads": (sub.c.leads.desc(), sub.c.domain.asc()),
        "recent": (sub.c.last_seen.desc(), sub.c.leads.desc()),
        "domain": (sub.c.domain.asc(),),
        "score": (sub.c.avg_score.desc(), sub.c.leads.desc()),
    }.get(sort, (sub.c.leads.desc(), sub.c.domain.asc()))

    total = session.execute(select(func.count()).select_from(sub)).scalar_one()
    rows = session.execute(
        select(sub).order_by(*order).limit(limit).offset(offset)
    ).all()

    domains = [row.domain for row in rows]
    emails_by_domain = _recent_emails(session, domains)
    crawl_by_domain = _crawl_state(session, domains)

    cards = []
    for row in rows:
        cards.append({
            "domain": row.domain,
            "company_name": row.company_name or "",
            "website": row.website or (f"https://{row.domain}" if row.domain else ""),
            "industry": row.industry or "",
            "source_name": row.source_name or "",
            "city": row.city or "",
            "country": row.country or "",
            "area_match": row.area_match or "UNKNOWN",
            "leads": row.leads,
            "unique_emails": row.unique_emails,
            "named_contacts": int(row.named or 0),
            "role_emails": int(row.role or 0),
            "average_score": round(float(row.avg_score or 0.0), 1),
            "last_seen": _iso(row.last_seen),
            "emails": emails_by_domain.get(row.domain, []),
            **crawl_by_domain.get(row.domain, {"pages_crawled": 0, "status": ""}),
        })

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "sort": sort,
        "domains": cards,
        "generated_at": _iso(_utc_now()),
    }


def _recent_emails(session: Session, domains: list[str]) -> dict[str, list[dict]]:
    """The most recent addresses per domain, newest first.

    One query for every domain on the page rather than one per card - a page of
    24 cards should cost two queries, not twenty-five.
    """
    if not domains:
        return {}

    rows = session.execute(
        select(
            Lead.id, Lead.company_domain, Lead.email, Lead.email_type,
            Lead.full_name, Lead.job_title, Lead.lead_score, Lead.created_at,
            Lead.contact_page_url, Lead.source_url,
        )
        .where(Lead.company_domain.in_(domains))
        .order_by(Lead.company_domain.asc(), Lead.id.desc())
    ).all()

    by_domain: dict[str, list[dict]] = {}
    for row in rows:
        bucket = by_domain.setdefault(row.company_domain, [])
        if len(bucket) >= CARD_EMAIL_LIMIT:
            continue
        bucket.append({
            "id": row.id,
            "email": row.email,
            "email_type": row.email_type or "",
            "full_name": row.full_name or "",
            "job_title": row.job_title or "",
            "score": row.lead_score or 0,
            "found_at": _iso(row.created_at),
            "page_url": row.contact_page_url or row.source_url or "",
        })
    return by_domain


def _crawl_state(session: Session, domains: list[str]) -> dict[str, dict]:
    """Pages crawled and the latest crawl status for each domain."""
    if not domains:
        return {}
    rows = session.execute(
        select(
            DiscoveredDomain.domain,
            func.coalesce(func.sum(DiscoveredDomain.pages_crawled), 0),
            func.max(DiscoveredDomain.status),
        )
        .where(DiscoveredDomain.domain.in_(domains))
        .group_by(DiscoveredDomain.domain)
    ).all()
    return {
        domain: {"pages_crawled": int(pages or 0), "status": status or ""}
        for domain, pages, status in rows
    }


def industries(session: Session) -> list[str]:
    """Industries that actually have leads, for the dashboard's filter."""
    rows = session.execute(
        select(Lead.industry)
        .where(Lead.industry != "")
        .group_by(Lead.industry)
        .order_by(func.count(Lead.id).desc())
    ).scalars().all()
    return [row for row in rows if row]


# ---------------------------------------------------------------------------
# division cards
# ---------------------------------------------------------------------------

#: Addresses previewed on a division card.
DIVISION_EMAIL_LIMIT = 6
#: How many recent leads to read when building those previews. Bounded so the
#: card previews cannot become a full table scan as the database grows.
RECENT_LEAD_WINDOW = 1500


def division_cards(session: Session) -> dict:
    """One card per Headfield division, with what has been harvested for it.

    Every division is returned, including the ones with nothing yet - a zero is
    the honest answer to "how much have we done here", and omitting the row
    would quietly hide a gap in coverage.
    """
    queries = dict(
        session.execute(select(LeadJob.id, LeadJob.search_query)).all()
    )

    # One row per (run, source) pair - a few hundred at most - carries every
    # count a card needs except the distinct-address one, which cannot be
    # summed across groups without double counting.
    grouped = session.execute(
        select(
            Lead.job_id,
            Lead.source_name,
            Lead.industry,
            func.count(Lead.id),
            func.sum(case((func.trim(Lead.full_name) != "", 1), else_=0)),
            func.sum(case((Lead.email_type == EmailType.ROLE.value, 1), else_=0)),
            func.sum(case((func.trim(Lead.phone) != "", 1), else_=0)),
            func.max(Lead.created_at),
            func.avg(Lead.lead_score),
        ).group_by(Lead.job_id, Lead.source_name, Lead.industry)
    ).all()

    buckets: dict[str, dict] = {}

    def bucket(key: str) -> dict:
        return buckets.setdefault(key, {
            "emails": 0, "named": 0, "role": 0, "with_phone": 0,
            "score_weight": 0.0, "last_seen": None,
            "jobs": set(), "sources": {}, "domains": set(), "unique": set(),
        })

    for job_pk, source_name, industry, count, named, role, phone, last, avg_score in grouped:
        key = divisions_module.classify(
            query=queries.get(job_pk, "") or "",
            source_name=source_name or "",
            industry=industry or "",
        )
        entry = bucket(key)
        entry["emails"] += count
        entry["named"] += int(named or 0)
        entry["role"] += int(role or 0)
        entry["with_phone"] += int(phone or 0)
        entry["score_weight"] += float(avg_score or 0.0) * count
        entry["jobs"].add(job_pk)
        if source_name:
            entry["sources"][source_name] = entry["sources"].get(source_name, 0) + count
        current = _as_utc(last)
        if current and (entry["last_seen"] is None or current > entry["last_seen"]):
            entry["last_seen"] = current

    # Distinct addresses and companies need per-lead identity, so read just
    # those three columns rather than whole rows.
    for job_pk, source_name, industry, email, domain in session.execute(
        select(Lead.job_id, Lead.source_name, Lead.industry,
               func.lower(Lead.email), Lead.company_domain)
    ).all():
        key = divisions_module.classify(
            query=queries.get(job_pk, "") or "",
            source_name=source_name or "",
            industry=industry or "",
        )
        entry = bucket(key)
        if email:
            entry["unique"].add(email)
        if domain:
            entry["domains"].add(domain)

    previews = _division_previews(session, queries)

    cards = []
    for division in divisions_module.DIVISIONS:
        entry = buckets.get(division.key)
        cards.append(_division_card(division, entry, previews.get(division.key, [])))

    leftover = buckets.get(divisions_module.UNCLASSIFIED)
    if leftover and leftover["emails"]:
        cards.append(_division_card(
            divisions_module.Division(
                key=divisions_module.UNCLASSIFIED,
                name="Unclassified",
                short="Unclassified",
                blurb="Runs that match no division yet",
            ),
            leftover,
            previews.get(divisions_module.UNCLASSIFIED, []),
        ))

    total = sum(card["emails"] for card in cards)
    return {
        "divisions": cards,
        "total_emails": total,
        "covered": sum(1 for card in cards if card["emails"] > 0),
        "generated_at": _iso(_utc_now()),
    }


def _division_card(division, entry: dict | None, emails: list[dict]) -> dict:
    base = divisions_module.as_dict(division)
    if not entry or not entry["emails"]:
        return {
            **base, "emails": 0, "unique_emails": 0, "companies": 0,
            "named_contacts": 0, "role_emails": 0, "with_phone": 0,
            "average_score": 0.0, "runs": 0, "last_seen": "",
            "top_sources": [], "recent_emails": [],
        }
    return {
        **base,
        "emails": entry["emails"],
        "unique_emails": len(entry["unique"]),
        "companies": len(entry["domains"]),
        "named_contacts": entry["named"],
        "role_emails": entry["role"],
        "with_phone": entry["with_phone"],
        "average_score": round(entry["score_weight"] / entry["emails"], 1),
        "runs": len(entry["jobs"]),
        "last_seen": _iso(entry["last_seen"]),
        "top_sources": [
            {"name": name, "emails": count}
            for name, count in sorted(entry["sources"].items(), key=lambda kv: -kv[1])[:3]
        ],
        "recent_emails": emails,
    }


def _division_previews(session: Session, queries: dict[int, str]) -> dict[str, list[dict]]:
    """The newest addresses per division, for the live preview on each card."""
    rows = session.execute(
        select(
            Lead.id, Lead.job_id, Lead.source_name, Lead.industry,
            Lead.email, Lead.email_type, Lead.full_name, Lead.company_name,
            Lead.company_domain, Lead.created_at,
        )
        .order_by(Lead.id.desc())
        .limit(RECENT_LEAD_WINDOW)
    ).all()

    previews: dict[str, list[dict]] = {}
    for row in rows:
        key = divisions_module.classify(
            query=queries.get(row.job_id, "") or "",
            source_name=row.source_name or "",
            industry=row.industry or "",
        )
        bucket = previews.setdefault(key, [])
        if len(bucket) >= DIVISION_EMAIL_LIMIT:
            continue
        bucket.append({
            "id": row.id,
            "email": row.email,
            "email_type": row.email_type or "",
            "full_name": row.full_name or "",
            "company_name": row.company_name or row.company_domain or "",
            "found_at": _iso(row.created_at),
        })
    return previews
