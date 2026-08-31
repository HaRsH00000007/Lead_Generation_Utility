"""Crawl stage: turn a queued company domain into extracted contacts.

A worker claims a ``crawl`` task, runs the existing per-domain crawler (all of
its politeness, SSRF, robots and browser-escalation policy intact), converts
each page's extraction into normalized, scored leads with the existing
extraction library, updates the ``companies`` row, and enqueues a ``quality``
task carrying the leads. It never touches uniqueness - that is the quality
stage's job - so a crawl can be retried safely.

Horizontally scalable: run many workers, in many processes, on many machines,
all claiming from the same durable queue.
"""

from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.constants import DomainStatus
from app.scraper.crawler import crawl_domain
from app.scraper.fetcher import Fetcher
from app.scraper.normalizer import build_leads
from app.scraper.scorer import apply_score

from .config import get_pipeline_settings
from .db import session_scope
from .models import Company, CompanyState, utcnow
from .queue import ClaimedTask, claim, complete, fail
from sqlalchemy import select

logger = logging.getLogger("pipeline.crawler")

# States a crawl can leave a company in, mapped from the crawler's own status.
_BLOCKED = {DomainStatus.BLOCKED}
_FAILED = {DomainStatus.FAILED}


async def crawl_one(fetcher: Fetcher, task: ClaimedTask) -> dict:
    """Crawl a single domain and return a serializable lead bundle."""
    settings = get_settings()
    psettings = get_pipeline_settings()
    domain = task.payload["domain"]
    url = task.payload.get("url") or f"https://{domain}"

    result = await crawl_domain(
        fetcher, domain, [url],
        config=settings,
        max_pages=psettings.pages_per_domain,
    )

    leads: list[dict] = []
    scored_leads: list = []
    for extraction in result.extractions:
        for lead in build_leads(
            extraction,
            source_url=extraction.url,
            company_name=result.company_name,
            company_domain=domain,
        ):
            scored = apply_score(lead)
            scored_leads.append(scored)
            leads.append(_lead_to_dict(scored, domain))

    _update_company(domain, result, len(leads), _best_geo(scored_leads))
    return {
        "domain": domain,
        "company_name": result.company_name,
        "status": result.status.value,
        "pages": result.pages_fetched,
        "leads": leads,
    }


def _best_geo(leads: list) -> dict:
    """Best published location among a domain's leads.

    A lead that names a country wins outright; otherwise the first that names a
    city or state. This is the company's *published* location, read from the
    crawl - not the discovery guess. Blank fields stay blank.
    """
    best = {"city": "", "state_region": "", "country": ""}
    for lead in leads:
        city = (getattr(lead, "city", "") or "").strip()
        state = (getattr(lead, "state", "") or "").strip()
        country = (getattr(lead, "country", "") or "").strip()
        if country:
            return {"city": city, "state_region": state, "country": country}
        if not (best["city"] or best["state_region"]) and (city or state):
            best = {"city": city, "state_region": state, "country": ""}
    return best


def _update_company(domain: str, result, contact_count: int,
                    geo: dict | None = None) -> None:
    with session_scope() as s:
        company = s.scalar(select(Company).where(Company.domain == domain))
        if company is None:
            return
        company.pages_crawled = (company.pages_crawled or 0) + result.pages_fetched
        if result.company_name and not company.name:
            company.name = result.company_name
        # Published geography from the crawl fills blanks only; a non-blank
        # discovery value is never overwritten with a blank.
        if geo:
            if geo.get("city") and not company.city:
                company.city = geo["city"]
            if geo.get("state_region") and not company.state_region:
                company.state_region = geo["state_region"]
            if geo.get("country") and not company.country:
                company.country = geo["country"]
        if result.status in _BLOCKED:
            company.state = CompanyState.BLOCKED.value
            company.last_error = result.status.value
        elif result.status in _FAILED:
            company.state = CompanyState.FAILED.value
            company.last_error = result.error or result.status.value
        else:
            company.state = CompanyState.CRAWLED.value
            company.crawled_at = utcnow()


def _lead_to_dict(lead, domain: str) -> dict:
    return {
        "email": (lead.email or "").lower().strip(),
        "email_type": lead.email_type,
        "first_name": lead.first_name,
        "last_name": lead.last_name,
        "full_name": lead.full_name,
        "job_title": lead.job_title,
        "phone": lead.phone,
        "company_domain": domain,
        "score": lead.lead_score,
        "score_reasons": list(lead.score_reasons or []),
        "source_url": lead.source_url,
        "extraction_method": getattr(lead, "extraction_method", ""),
    }


async def run_crawl_loop(stop: asyncio.Event, worker_id: int = 0) -> None:
    """One crawl worker: claim, crawl, enqueue quality, settle - forever."""
    from .queue import enqueue
    psettings = get_pipeline_settings()
    fetcher = Fetcher()
    await fetcher.start()
    try:
        while not stop.is_set():
            tasks = claim("crawl", limit=1)
            if not tasks:
                await _sleep_or_stop(stop, 1.0)
                continue
            task = tasks[0]
            try:
                bundle = await crawl_one(fetcher, task)
                if bundle["leads"]:
                    enqueue("quality", bundle)
                complete(task.id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state = fail(task.id, f"{type(exc).__name__}: {exc}")
                logger.warning("crawl worker=%s domain=%s failed (%s): %s",
                               worker_id, task.payload.get("domain"), state, exc)
    finally:
        await fetcher.close()


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
