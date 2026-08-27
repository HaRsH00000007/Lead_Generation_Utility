"""The frontier: the one place a company enters the system.

Every feeder funnels raw candidates through ``admit()``. It canonicalizes the
domain (PSL), rejects what should never be crawled (platforms, social, SSRF
targets, an operator blocklist), upserts the ``companies`` row, and - only for
a genuinely new or refresh-due company - enqueues a crawl task. Uniqueness is
the ``companies.domain`` constraint, so two feeders discovering the same
company on the same second cannot create two rows: the second one loses the
insert race and is treated as a duplicate sighting.

This is what makes "1M unique companies" a countable, enforceable quantity
instead of a hopeful CSV merge.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.constants import NON_COMPANY_DOMAINS, SOCIAL_DOMAINS
from app.scraper.validators import is_safe_url, registrable_domain

from .config import get_pipeline_settings
from .db import session_scope
from .models import Company, CompanyState, SourceStat, utcnow
from .queue import enqueue


@dataclass
class Candidate:
    """What a feeder emits: a domain or URL, plus whatever it already knows."""
    url: str
    source: str
    name: str = ""
    industry: str = ""
    city: str = ""
    country: str = ""
    phone: str = ""
    hints: dict = field(default_factory=dict)


@dataclass
class AdmitResult:
    accepted: int = 0        # brand-new companies queued to crawl
    refreshed: int = 0       # existing companies re-queued (stale)
    duplicates: int = 0      # already known, still fresh
    rejected: int = 0        # platform/social/unsafe/blocklisted


_blocklist_cache: set[str] | None = None


def _blocklist() -> set[str]:
    global _blocklist_cache
    if _blocklist_cache is None:
        base = set(NON_COMPANY_DOMAINS) | set(SOCIAL_DOMAINS)
        path = get_pipeline_settings().frontier_blocklist_file
        if path and Path(path).exists():
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                line = line.strip().lower()
                if line and not line.startswith("#"):
                    base.add(line)
        _blocklist_cache = base
    return _blocklist_cache


def reset_blocklist_cache() -> None:
    global _blocklist_cache
    _blocklist_cache = None


def canonical_domain(url: str) -> str:
    """PSL registrable domain, or "" if the input has no usable host."""
    return registrable_domain(url)


def _is_crawlable(domain: str, url: str) -> bool:
    if not domain or "." not in domain:
        return False
    if domain in _blocklist():
        return False
    # SSRF/scheme guard without DNS - the crawler resolves for real later;
    # here we only cheaply reject file://, javascript:, private literals.
    if not is_safe_url(url if "://" in url else f"https://{domain}",
                       resolve_dns=False):
        return False
    return True


def admit(candidates: list[Candidate]) -> AdmitResult:
    """Bring a batch of raw candidates into the company universe."""
    result = AdmitResult()
    settings = get_pipeline_settings()
    stale_before = utcnow() - timedelta(days=settings.recrawl_after_days)

    # Collapse within-batch duplicates so N sightings of one domain are one
    # upsert and one crawl decision.
    by_domain: dict[str, Candidate] = {}
    per_source: dict[str, int] = {}
    for cand in candidates:
        per_source[cand.source] = per_source.get(cand.source, 0) + 1
        domain = canonical_domain(cand.url)
        if not _is_crawlable(domain, cand.url):
            result.rejected += 1
            continue
        by_domain.setdefault(domain, cand)

    for domain, cand in by_domain.items():
        outcome = _upsert_company(domain, cand, stale_before)
        if outcome == "accepted":
            result.accepted += 1
            enqueue("crawl", {"domain": domain, "url": cand.url},
                    dedup_key=domain)
        elif outcome == "refreshed":
            result.refreshed += 1
            enqueue("crawl", {"domain": domain, "url": cand.url},
                    dedup_key=domain)
        else:
            result.duplicates += 1

    _record_source_stats(per_source, result)
    return result


def _upsert_company(domain: str, cand: Candidate, stale_before) -> str:
    """Insert or touch one company. Returns accepted/refreshed/duplicate."""
    with session_scope() as s:
        existing = s.scalar(select(Company).where(Company.domain == domain))
        if existing is None:
            company = Company(
                domain=domain,
                name=cand.name,
                website_url=cand.url if "://" in cand.url else f"https://{domain}",
                industry=cand.industry,
                city=cand.city,
                country=cand.country,
                phone=cand.phone,
                state=CompanyState.QUEUED.value,
                sources={cand.source: utcnow().isoformat()},
            )
            s.add(company)
            try:
                s.flush()
            except IntegrityError:
                # Lost the insert race to a concurrent feeder; treat as a
                # duplicate sighting of the row that won.
                s.rollback()
                return _touch_existing(domain, cand)
            return "accepted"

        # Known company: enrich blanks, add the source sighting.
        _enrich(existing, cand)
        if existing.sources is None:
            existing.sources = {}
        if cand.source not in existing.sources:
            existing.sources = {**existing.sources, cand.source: utcnow().isoformat()}
        crawled = existing.crawled_at
        if crawled is not None and crawled < stale_before:
            existing.state = CompanyState.QUEUED.value
            return "refreshed"
        return "duplicate"


def _touch_existing(domain: str, cand: Candidate) -> str:
    with session_scope() as s:
        existing = s.scalar(select(Company).where(Company.domain == domain))
        if existing is None:
            return "duplicate"
        if existing.sources is None:
            existing.sources = {}
        if cand.source not in existing.sources:
            existing.sources = {**existing.sources, cand.source: utcnow().isoformat()}
    return "duplicate"


def _enrich(company: Company, cand: Candidate) -> None:
    if not company.name and cand.name:
        company.name = cand.name
    if not company.industry and cand.industry:
        company.industry = cand.industry
    if not company.city and cand.city:
        company.city = cand.city
    if not company.country and cand.country:
        company.country = cand.country
    if not company.phone and cand.phone:
        company.phone = cand.phone


def _record_source_stats(per_source: dict[str, int], result: AdmitResult) -> None:
    if not per_source:
        return
    with session_scope() as s:
        for source, emitted in per_source.items():
            row = s.scalar(select(SourceStat).where(SourceStat.source == source))
            if row is None:
                row = SourceStat(source=source, candidates_emitted=0,
                                 accepted=0, rejected=0, contacts_yielded=0)
                s.add(row)
            row.candidates_emitted = (row.candidates_emitted or 0) + emitted
        # Attributing batch-level accept/reject proportionally is imprecise;
        # instead record run totals against the source that dominated the batch.
        if len(per_source) == 1:
            (only,) = per_source
            row = s.scalar(select(SourceStat).where(SourceStat.source == only))
            row.accepted = (row.accepted or 0) + result.accepted + result.refreshed
            row.rejected = (row.rejected or 0) + result.rejected


def universe_size() -> int:
    """How many unique companies exist. The headline metric."""
    with session_scope() as s:
        return int(s.scalar(select(func.count()).select_from(Company)) or 0)


def crawled_count() -> int:
    with session_scope() as s:
        return int(s.scalar(
            select(func.count()).select_from(Company)
            .where(Company.state == CompanyState.CRAWLED.value)
        ) or 0)
