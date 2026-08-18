"""Lead querying: filtering, sorting, pagination and facets."""

from __future__ import annotations

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from ..models.job import DiscoveredDomain, LeadJob
from ..models.lead import Lead

SORTABLE = {
    "lead_score": Lead.lead_score,
    "relevance_score": Lead.relevance_score,
    "full_name": Lead.full_name,
    "company_name": Lead.company_name,
    "email": Lead.email,
    "city": Lead.city,
    "industry": Lead.industry,
    "email_type": Lead.email_type,
    "created_at": Lead.created_at,
}


def build_query(
    job_pk: int,
    *,
    search: str | None = None,
    min_score: int | None = None,
    max_score: int | None = None,
    email_types: list[str] | None = None,
    industries: list[str] | None = None,
    cities: list[str] | None = None,
    companies: list[str] | None = None,
    has_phone: bool | None = None,
    has_name: bool | None = None,
    has_title: bool | None = None,
    lead_ids: list[int] | None = None,
) -> Select:
    query = select(Lead).where(Lead.job_id == job_pk)

    if lead_ids:
        query = query.where(Lead.id.in_(lead_ids))
    if search:
        pattern = f"%{search.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(Lead.email).like(pattern),
                func.lower(Lead.full_name).like(pattern),
                func.lower(Lead.company_name).like(pattern),
                func.lower(Lead.company_domain).like(pattern),
                func.lower(Lead.job_title).like(pattern),
                func.lower(Lead.city).like(pattern),
                func.lower(Lead.industry).like(pattern),
            )
        )
    if min_score is not None:
        query = query.where(Lead.lead_score >= min_score)
    if max_score is not None:
        query = query.where(Lead.lead_score <= max_score)
    if email_types:
        query = query.where(Lead.email_type.in_(email_types))
    if industries:
        query = query.where(Lead.industry.in_(industries))
    if cities:
        query = query.where(Lead.city.in_(cities))
    if companies:
        query = query.where(Lead.company_name.in_(companies))
    if has_phone is True:
        query = query.where(Lead.phone != "")
    elif has_phone is False:
        query = query.where(Lead.phone == "")
    if has_name is True:
        query = query.where(Lead.full_name != "")
    elif has_name is False:
        query = query.where(Lead.full_name == "")
    if has_title is True:
        query = query.where(Lead.job_title != "")
    elif has_title is False:
        query = query.where(Lead.job_title == "")
    return query


def apply_sort(query: Select, sort_by: str, direction: str) -> Select:
    column = SORTABLE.get(sort_by, Lead.lead_score)
    ordering = column.asc() if direction.lower() == "asc" else column.desc()
    # Stable secondary key so pagination never repeats or drops rows.
    return query.order_by(ordering, Lead.id.asc())


def count_query(session: Session, query: Select) -> int:
    subquery = query.with_only_columns(Lead.id).order_by(None).subquery()
    return session.execute(select(func.count()).select_from(subquery)).scalar_one()


def facets(session: Session, job_pk: int) -> dict[str, list[dict]]:
    """Filter options with counts, computed in a handful of grouped queries."""

    def group(column, limit: int = 40) -> list[dict]:
        rows = session.execute(
            select(column, func.count(Lead.id))
            .where(Lead.job_id == job_pk, column != "")
            .group_by(column)
            .order_by(func.count(Lead.id).desc())
            .limit(limit)
        ).all()
        return [{"value": value, "count": count} for value, count in rows]

    score_rows = session.execute(
        select(Lead.lead_score).where(Lead.job_id == job_pk)
    ).scalars().all()
    buckets = {"90-100": 0, "75-89": 0, "60-74": 0, "40-59": 0, "0-39": 0}
    for score in score_rows:
        if score >= 90:
            buckets["90-100"] += 1
        elif score >= 75:
            buckets["75-89"] += 1
        elif score >= 60:
            buckets["60-74"] += 1
        elif score >= 40:
            buckets["40-59"] += 1
        else:
            buckets["0-39"] += 1

    return {
        "email_type": group(Lead.email_type),
        "industry": group(Lead.industry),
        "city": group(Lead.city),
        "company_name": group(Lead.company_name, 60),
        "score_buckets": [{"value": k, "count": v} for k, v in buckets.items()],
    }


def score_distribution(session: Session, job_pk: int) -> dict[str, int]:
    return {item["value"]: item["count"] for item in facets(session, job_pk)["score_buckets"]}


def email_type_breakdown(session: Session, job_pk: int) -> dict[str, int]:
    rows = session.execute(
        select(Lead.email_type, func.count(Lead.id))
        .where(Lead.job_id == job_pk)
        .group_by(Lead.email_type)
    ).all()
    return {value: count for value, count in rows}


def domain_summaries(session: Session, job_pk: int, limit: int | None = None) -> list[DiscoveredDomain]:
    query = (
        select(DiscoveredDomain)
        .where(DiscoveredDomain.job_id == job_pk)
        .order_by(DiscoveredDomain.leads_found.desc(), DiscoveredDomain.relevance_score.desc())
    )
    if limit:
        query = query.limit(limit)
    return list(session.execute(query).scalars().all())


def job_by_public_id(session: Session, job_id: str) -> LeadJob | None:
    return session.execute(select(LeadJob).where(LeadJob.job_id == job_id)).scalar_one_or_none()
