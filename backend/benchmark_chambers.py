"""Chambers profile-resolution benchmark (specification section 10).

Runs the real pipeline against one real public listing page and reports the
measured funnel. Nothing is simulated and nothing is asserted - the point is to
find out what the page actually yields.

    python benchmark_chambers.py                     # full run (crawls firms)
    python benchmark_chambers.py --discovery-only    # stop after resolution
    python benchmark_chambers.py --url <other-url>

Every request goes through the normal Fetcher, so robots.txt, rate limits and
the SSRF guard all apply exactly as they do in production.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
import uuid

from app.config import Settings, settings as base_settings
from app.db.session import init_db, session_scope
from app.models.job import LeadJob
from app.models.lead import Lead
from app.scraper.fetcher import Fetcher
from app.scraper.parser import parse
from app.scraper.source_analyzer import classify_source
from app.services.crawl_service import analyze_source, profile_candidates
from app.scrapers.profile_resolver import ProfileResolver

CHAMBERS_URL = "https://www.chambers-associate.com/law-firms/new-yorks-top-law-firms"


def _row(label: str, value) -> None:
    print(f"  {label:.<42} {value}")


async def measure_before(url: str, config: Settings) -> dict:
    """The link-only view: what the crawler saw before profile resolution."""
    from app.scraper.links import build_candidates, is_company_candidate

    async with Fetcher(config) as fetcher:
        fetch = await fetcher.fetch(url)
        if not fetch.ok:
            return {"error": fetch.status.value}
        page = parse(fetch.html, fetch.final_url)
        analysis = classify_source(fetch.final_url, page)
        candidates = build_candidates(
            page.links(), fetch.final_url,
            intent_keywords=analysis.intent.keyword_tuple(),
        )
        external = {
            c.domain for c in candidates
            if c.is_external and is_company_candidate(c.url) and c.domain
        }
        return {
            "fetch_status": fetch.status.value,
            "source_type": analysis.source_type.value,
            "signals": analysis.detected_signals,
            "candidate_links": len(candidates),
            "external_company_domains": len(external),
            "profile_links": analysis.profile_link_count,
        }


async def measure_discovery(url: str, config: Settings) -> dict:
    """Listing -> profile candidates -> resolved company domains."""
    started = time.perf_counter()
    async with Fetcher(config) as fetcher:
        source = await analyze_source(fetcher, url, config)
        candidates = profile_candidates(source, config)

        resolver = ProfileResolver(fetcher, config=config, intent=source.intent)
        resolved = await resolver.resolve_many(
            candidates, limit=config.discovery_max_profile_fetches
        )

    domains = sorted({c.domain for c in candidates if c.domain})
    return {
        "elapsed": time.perf_counter() - started,
        "listing_pages": 1 + len(source.pagination_pages),
        "profiles_discovered": len(candidates),
        "profiles_fetched": sum(1 for r in resolved if r.fetched),
        "profiles_failed": sum(1 for r in resolved if not r.fetched),
        "profiles_resolved": sum(1 for r in resolved if r.resolved),
        "company_domains": domains,
        "unresolved": [
            (r.company_name or r.profile_url, r.error or "no website on profile")
            for r in resolved if not r.resolved
        ],
    }


async def run_full_pipeline(url: str, config: Settings) -> dict:
    """The complete job, exactly as the API would run it."""
    from app.services.extraction_service import ExtractionPipeline, RunOverrides
    from app.source.analyzer import route_input

    init_db()
    job_id = f"benchmark-{uuid.uuid4().hex[:8]}"
    with session_scope() as session:
        session.add(LeadJob(
            job_id=job_id, source_url=url, input_kind="DIRECT_WEBPAGE",
            input_value=url, status="PENDING", stage="QUEUED",
            settings_snapshot={}, search_intent={}, failure_breakdown={}, notes=[],
        ))

    pipeline = ExtractionPipeline(
        job_id, parsed=route_input(url), config=config,
        overrides=RunOverrides(),
    )
    await pipeline.run()

    with session_scope() as session:
        job = session.query(LeadJob).filter(LeadJob.job_id == job_id).one()
        leads = session.query(Lead).filter(Lead.job_id == job.id).all()
        return {
            "job_id": job_id,
            "status": job.status,
            "error": job.error,
            "runtime": job.runtime_seconds,
            "funnel": job.funnel(),
            "notes": list(job.notes or []),
            "leads": [
                {
                    "email": l.email, "name": l.full_name, "title": l.job_title,
                    "company": l.company_name, "domain": l.company_domain,
                    "phone": l.phone, "source": l.source_name,
                    "profile": l.directory_profile_url,
                    "page": l.contact_page_url,
                }
                for l in leads
            ],
        }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=CHAMBERS_URL)
    parser.add_argument("--discovery-only", action="store_true")
    parser.add_argument("--max-profiles", type=int, default=80)
    parser.add_argument("--max-domains", type=int, default=60)
    parser.add_argument("--pages-per-domain", type=int, default=6)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.ERROR,
        format="%(levelname)s %(name)s | %(message)s",
    )

    config = Settings(
        **{
            **base_settings.model_dump(),
            "discovery_max_profile_fetches": args.max_profiles,
            "max_domains_per_run": args.max_domains,
            "max_pages_per_domain": args.pages_per_domain,
            "max_total_pages": args.max_domains * args.pages_per_domain + 200,
        }
    )

    print("=" * 78)
    print("CHAMBERS PROFILE-RESOLUTION BENCHMARK")
    print(f"URL: {args.url}")
    print("=" * 78)

    print("\nBEFORE - link-only discovery (what the crawler saw previously)")
    before = await measure_before(args.url, config)
    if "error" in before:
        print(f"  Could not fetch the page: {before['error']}")
        return 1
    _row("fetch status", before["fetch_status"])
    _row("classified as", before["source_type"])
    _row("classification signals", ", ".join(before["signals"]) or "-")
    _row("candidate links", before["candidate_links"])
    _row("EXTERNAL COMPANY DOMAINS", before["external_company_domains"])
    _row("internal profile links seen", before["profile_links"])

    print("\nAFTER - profile resolution")
    discovery = await measure_discovery(args.url, config)
    _row("listing pages processed", discovery["listing_pages"])
    _row("profile pages discovered", discovery["profiles_discovered"])
    _row("profile pages fetched", discovery["profiles_fetched"])
    _row("profile pages failed", discovery["profiles_failed"])
    _row("profiles yielding a website", discovery["profiles_resolved"])
    _row("UNIQUE COMPANY DOMAINS", len(discovery["company_domains"]))
    _row("elapsed", f"{discovery['elapsed']:.1f}s")

    print("\n  Company domains discovered:")
    for index, domain in enumerate(discovery["company_domains"], 1):
        print(f"    {index:3d}. {domain}")

    if discovery["unresolved"]:
        print(f"\n  Not resolved ({len(discovery['unresolved'])}):")
        for name, reason in discovery["unresolved"][:15]:
            print(f"    - {str(name)[:48]:50s} {reason}")

    if args.discovery_only:
        print("\n(--discovery-only: stopping before the company crawl.)")
        return 0

    print("\nFULL PIPELINE - crawling the discovered company websites")
    result = await run_full_pipeline(args.url, config)
    funnel = result["funnel"]
    print(f"  job {result['job_id']} -> {result['status']} in {result['runtime']:.1f}s")
    if result["error"]:
        print(f"  error: {result['error']}")

    print()
    for label, key in (
        ("listing pages discovered", "source_pages_processed"),
        ("profile pages discovered", "profiles_discovered"),
        ("profile pages fetched", "profiles_fetched"),
        ("company websites extracted", "profiles_resolved"),
        ("unique company domains", "unique_companies"),
        ("domains queued", "domains_queued"),
        ("company domains crawled", "domains_crawled"),
        ("domains failed", "domains_failed"),
        ("pages crawled", "pages_crawled"),
        ("emails discovered", "emails_found"),
        ("people discovered", "contacts_found"),
        ("role addresses", "role_emails"),
        ("duplicates removed", "duplicates_removed"),
        ("low quality removed", "low_quality_removed"),
        ("FINAL LEADS", "final_leads"),
    ):
        _row(label, funnel.get(key, 0))

    phones = sum(1 for lead in result["leads"] if lead["phone"])
    named = sum(1 for lead in result["leads"] if lead["name"])
    _row("phones discovered", phones)
    _row("leads with a person's name", named)

    if result["notes"]:
        print("\n  Run notes:")
        for note in result["notes"]:
            print(f"    - {note}")

    print("\n  Sample leads:")
    for lead in result["leads"][:15]:
        print(f"    {lead['email'][:44]:46s} {lead['name'][:22]:24s} {lead['domain']}")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
