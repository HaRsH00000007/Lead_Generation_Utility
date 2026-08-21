"""Live geography benchmark: does the crawl budget now buy in-area leads?

    python benchmark_geo.py --query "Accounting firms in New York City"

Reports discovery, the geographic plan (what was found before any crawl), the
crawl itself, and the leads - plus the two ratios that matter:

    IN_AREA / final leads      is the output relevant?
    IN_AREA / domains crawled  was the budget spent well?

Every fetch goes through the normal Fetcher, so robots, the SSRF guard and the
browser budgets all apply exactly as in production.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import logging
import re
import sys
import time
import uuid

from app.config import Settings, settings as base_settings
from app.db.session import init_db, session_scope
from app.models.job import LeadJob
from app.models.lead import Lead


def row(label: str, value) -> None:
    print(f"  {label:.<40} {value}")


async def run(query: str, config: Settings, target: int) -> dict:
    from app.services.extraction_service import ExtractionPipeline, RunOverrides
    from app.source.analyzer import route_input

    init_db()
    job_id = f"geo-{uuid.uuid4().hex[:8]}"
    with session_scope() as s:
        s.add(LeadJob(job_id=job_id, source_url="", input_kind="SEARCH_QUERY",
                      input_value=query, search_query=query, status="PENDING",
                      stage="QUEUED", settings_snapshot={}, search_intent={},
                      failure_breakdown={}, notes=[]))

    started = time.perf_counter()
    pipeline = ExtractionPipeline(job_id, parsed=route_input(query), config=config,
                                  overrides=RunOverrides(target_leads=target))
    await pipeline.run()
    elapsed = time.perf_counter() - started

    with session_scope() as s:
        job = s.execute(
            __import__("sqlalchemy").select(LeadJob).where(LeadJob.job_id == job_id)
        ).scalar_one()
        leads = s.execute(
            __import__("sqlalchemy").select(Lead).where(Lead.job_id == job.id)
        ).scalars().all()
        return {
            "query": query, "job_id": job_id, "elapsed": elapsed,
            "status": job.status, "error": job.error,
            "funnel": job.funnel(), "notes": list(job.notes or []),
            "geo_plan": (job.discovery_report or {}).get("geo_plan", {}),
            "geo_probe": (job.discovery_report or {}).get("geo_probe", {}),
            "lanes": (job.settings_snapshot or {}).get("browser_lanes", {}),
            "leads": [
                {"email": l.email, "name": l.full_name, "company": l.company_name,
                 "domain": l.company_domain, "city": l.city, "state": l.state,
                 "country": l.country, "tier": l.geo_tier or "UNKNOWN",
                 "conf": l.geo_confidence or "unknown",
                 "area": l.area_match or "UNKNOWN",
                 "inferred": bool(l.is_inferred_email)}
                for l in leads
            ],
        }


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def report(result: dict) -> None:
    f = result["funnel"]
    leads = result["leads"]
    tiers = collections.Counter(l["tier"] for l in leads)
    conf = collections.Counter(l["conf"] for l in leads)

    print("\n" + "=" * 78)
    print(f"QUERY: {result['query']}")
    print(f"job {result['job_id']} -> {result['status']} in {result['elapsed']:.0f}s")
    if result["error"]:
        print(f"error: {result['error'][:160]}")
    print("=" * 78)

    print("\nDISCOVERY")
    for label, key in (("listings seen (source pages)", "source_pages_processed"),
                       ("unique companies", "unique_companies"),
                       ("profiles discovered", "profiles_discovered"),
                       ("profiles resolved", "profiles_resolved")):
        row(label, f.get(key, 0))

    if result["geo_plan"]:
        print("\nGEOGRAPHIC PLAN (all discovered, before the crawl budget)")
        for tier in ("EXACT_CITY", "METRO_AREA", "STATE", "COUNTRY", "UNKNOWN", "OUT_OF_AREA"):
            row(tier.lower(), result["geo_plan"].get(tier, 0))

    print("\nCRAWLING")
    for label, key in (("domains queued", "domains_queued"),
                       ("domains crawled", "domains_crawled"),
                       ("pages crawled", "pages_crawled"),
                       ("domains failed", "domains_failed"),
                       ("domains blocked", "domains_blocked")):
        row(label, f.get(key, 0))

    print("\nLEADS")
    for label, key in (("emails found", "emails_found"),
                       ("named contacts", "contacts_found"),
                       ("role contacts", "role_emails"),
                       ("duplicates removed", "duplicates_removed"),
                       ("final clean leads", "final_leads")):
        row(label, f.get(key, 0))

    print("\nGEOGRAPHY OF FINAL LEADS")
    for tier in ("EXACT_CITY", "METRO_AREA", "STATE", "COUNTRY", "UNKNOWN", "OUT_OF_AREA"):
        row(tier.lower(), tiers.get(tier, 0))

    print("\nGEO CONFIDENCE OF FINAL LEADS")
    for source, count in conf.most_common():
        row(source, count)

    print("\nQUALITY")
    emails = [l["email"] for l in leads]
    malformed = [e for e in emails if not EMAIL_RE.match(e)]
    row("malformed emails", len(malformed))
    row("duplicate emails", len(emails) - len(set(emails)))
    row("inferred emails", sum(1 for l in leads if l["inferred"]))

    qualified = sum(tiers.get(t, 0) for t in ("EXACT_CITY", "METRO_AREA", "STATE"))
    crawled = max(1, f.get("domains_crawled", 0))
    total = max(1, len(leads))
    print("\nTHE RATIOS THAT MATTER")
    row("IN_AREA leads (city+metro+state)", qualified)
    row("IN_AREA / final leads", f"{qualified}/{len(leads)} = {qualified / total * 100:.1f}%")
    row("IN_AREA / domains crawled", f"{qualified}/{f.get('domains_crawled', 0)} = {qualified / crawled:.2f}")
    row("leads per deep-crawled domain", f"{len(leads) / crawled:.2f}")

    if leads:
        print("\n  Sample in-area leads:")
        shown = [l for l in leads if l["tier"] in ("EXACT_CITY", "METRO_AREA", "STATE")][:8]
        for l in shown or leads[:5]:
            place = ", ".join(p for p in (l["city"], l["state"], l["country"]) if p) or "-"
            print(f"    {l['email'][:40]:42s} {l['tier']:<11} {place[:28]:<30} {l['conf']}")
    if result["notes"]:
        print("\n  Notes:")
        for n in result["notes"][:6]:
            print(f"    - {n}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--query", action="append", required=True)
    parser.add_argument("--target", type=int, default=60)
    parser.add_argument("--max-domains", type=int, default=40)
    parser.add_argument("--max-profiles", type=int, default=60)
    parser.add_argument("--pages-per-domain", type=int, default=5)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.ERROR,
                        format="%(levelname)s %(name)s | %(message)s")

    config = Settings(**{**base_settings.model_dump(),
                         "max_domains_per_run": args.max_domains,
                         "max_pages_per_domain": args.pages_per_domain,
                         "discovery_max_profile_fetches": args.max_profiles,
                         "max_total_pages": args.max_domains * args.pages_per_domain + 300})

    for query in args.query:
        report(await run(query, config, args.target))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
