"""Read/write helpers for the resumable profile cache.

Kept separate from the resolver so the resolver stays a pure web component and
the persistence concern lives with the other services. All functions are
synchronous and are called through ``asyncio.to_thread`` from async code, the
same pattern the extraction pipeline already uses for database work.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select

from ..db.session import session_scope
from ..models.profile_cache import TERMINAL_STATUSES, ProfileCache, ProfileCacheStatus
from ..scraper.validators import registrable_domain

logger = logging.getLogger(__name__)


#: Bump this whenever profile extraction changes what it writes to the cache.
#: Rows stamped with a different version are ignored rather than trusted.
#:
#: v2: the searched city was being stamped onto every candidate, so 424 of 575
#: cached rows recorded a company location of "New York City" that no page ever
#: published. Cached geography cannot be trusted across a change like that.
CACHE_LOGIC_VERSION = 2


def load_known(profile_urls: list[str]) -> dict[str, ProfileCache]:
    """Cached rows for the given profile URLs, keyed by URL."""
    if not profile_urls:
        return {}
    known: dict[str, ProfileCache] = {}
    with session_scope() as session:
        # Chunked so a very large discovery batch cannot build an oversized
        # IN (...) clause.
        for start in range(0, len(profile_urls), 500):
            chunk = profile_urls[start : start + 500]
            rows = session.execute(
                select(ProfileCache).where(ProfileCache.profile_url.in_(chunk))
            ).scalars().all()
            for row in rows:
                session.expunge(row)
                known[row.profile_url] = row
    return known


def partition(profile_urls: list[str]) -> tuple[dict[str, ProfileCache], list[str]]:
    """Split into (already answered, still to fetch).

    A profile that resolved - or that we know publishes no website - is never
    fetched again. One that was blocked or failed is offered back for retry,
    because a later run has a fresh session budget.
    """
    known = load_known(profile_urls)
    pending = [
        url for url in profile_urls
        if url not in known or known[url].status not in TERMINAL_STATUSES
    ]
    settled = {url: row for url, row in known.items() if row.status in TERMINAL_STATUSES}
    return settled, pending


def record(
    profile_url: str,
    *,
    status: str,
    company_name: str = "",
    company_domain: str = "",
    website_url: str = "",
    phone: str = "",
    city: str = "",
    country: str = "",
    source_name: str = "",
    error: str = "",
) -> None:
    """Upsert one profile outcome."""
    if not profile_url:
        return
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        row = session.execute(
            select(ProfileCache).where(ProfileCache.profile_url == profile_url)
        ).scalar_one_or_none()
        if row is None:
            row = ProfileCache(profile_url=profile_url[:600], attempts=0)
            session.add(row)
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        row.status = status
        row.source_domain = registrable_domain(profile_url)[:255]
        if source_name:
            row.source_name = source_name[:160]
        if company_name:
            row.company_name = company_name[:255]
        if company_domain:
            row.company_domain = company_domain[:255]
        if website_url:
            row.website_url = website_url
        if phone:
            row.phone = phone[:64]
        if city:
            row.city = city[:120]
        if country:
            row.country = country[:120]
        row.last_error = (error or "")[:300]


def record_many(entries: list[dict]) -> int:
    """Batch upsert. Returns rows written."""
    written = 0
    for entry in entries:
        try:
            record(**entry)
            written += 1
        except Exception as exc:  # pragma: no cover - never fail a run on cache write
            logger.warning("profile cache write failed: %s", exc)
    return written


def stats(source_domain: str = "") -> dict:
    """Counts by status, optionally for one directory."""
    from sqlalchemy import func

    with session_scope() as session:
        query = select(ProfileCache.status, func.count(ProfileCache.id))
        if source_domain:
            query = query.where(ProfileCache.source_domain == source_domain)
        rows = session.execute(query.group_by(ProfileCache.status)).all()
    out = {status: count for status, count in rows}
    out["total"] = sum(out.values())
    return out


def resolved_domains(source_domain: str = "") -> list[str]:
    """Every company domain resolved so far - the accumulated asset."""
    with session_scope() as session:
        query = select(ProfileCache.company_domain).where(
            ProfileCache.status == ProfileCacheStatus.RESOLVED,
            ProfileCache.company_domain != "",
        )
        if source_domain:
            query = query.where(ProfileCache.source_domain == source_domain)
        return sorted({d for (d,) in session.execute(query).all() if d})
