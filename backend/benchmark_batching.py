"""Batch-size benchmark for the per-domain company crawl.

Runs the same real company domains through ``crawl_domain`` at several batch
sizes and reports what actually changed. Nothing is simulated; every page is a
real fetch through the normal Fetcher, so robots, the SSRF guard and per-host
rate limiting all apply exactly as in production.

    python benchmark_batching.py                      # 1,3,5,10 over the default set
    python benchmark_batching.py --sizes 1 4          # just two
    python benchmark_batching.py --engine auto        # allow browser escalation
    python benchmark_batching.py --domains a.com b.com

Batch size 1 is the original strictly-sequential crawl, so it is the control.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import logging
import statistics
import sys
import time

import psutil

from app.config import Settings, settings as base_settings
from app.crawler.config import CrawlConfig, CrawlEngine
from app.scraper.crawler import crawl_domain
from app.scraper.fetcher import Fetcher

#: Law firms discovered by the Chambers benchmark - a realistic mixture of
#: static marketing sites, JS-heavy people directories and CMS builds.
DEFAULT_DOMAINS = [
    "alston.com", "arnoldporter.com", "bakerbotts.com", "bracewell.com",
    "cahill.com", "cliffordchance.com", "cov.com", "cozen.com",
    "cravath.com", "davispolk.com", "dechert.com", "foleyhoag.com",
    "fr.com", "goodwinlaw.com", "gtlaw.com", "hsgllp.com",
    "kslaw.com", "linklaters.com", "lw.com", "milbank.com",
    "mofo.com", "nortonrosefulbright.com", "paulweiss.com", "pillsburylaw.com",
    "proskauer.com", "reedsmith.com", "sewkis.com", "stblaw.com",
    "sullcrom.com", "vedder.com", "velaw.com", "wilmerhale.com",
]


class Sampler:
    """Peak RSS of this process while a run is in flight."""

    def __init__(self) -> None:
        self.process = psutil.Process()
        self.peak_mb = 0.0
        self.start_mb = 0.0
        self._task: asyncio.Task | None = None

    async def _sample(self) -> None:
        while True:
            rss = self.process.memory_info().rss / (1024 * 1024)
            self.peak_mb = max(self.peak_mb, rss)
            await asyncio.sleep(0.25)

    async def __aenter__(self) -> "Sampler":
        gc.collect()
        self.start_mb = self.peak_mb = self.process.memory_info().rss / (1024 * 1024)
        self.process.cpu_percent(None)          # prime the CPU counter
        self._task = asyncio.create_task(self._sample())
        return self

    async def __aexit__(self, *exc) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


async def run_one(
    domains: list[str],
    batch_size: int,
    settings: Settings,
    crawl_config: CrawlConfig,
    max_pages: int,
) -> dict:
    """Crawl every domain at one batch size and collect the totals."""
    started = time.perf_counter()
    per_domain: list[float] = []
    totals = dict(
        pages=0, failed=0, emails=0, people=0, phones=0, links=0,
        domains_ok=0, domains_failed=0,
    )

    async with Sampler() as sampler:
        async with Fetcher(settings, crawl_config=crawl_config) as fetcher:
            for domain in domains:
                domain_started = time.perf_counter()
                try:
                    result = await crawl_domain(
                        fetcher, domain, [],
                        config=settings, max_pages=max_pages, batch_size=batch_size,
                    )
                except Exception as exc:                     # never abort the sweep
                    logging.warning("crawl_domain failed for %s: %s", domain, exc)
                    totals["domains_failed"] += 1
                    per_domain.append(time.perf_counter() - domain_started)
                    continue

                per_domain.append(time.perf_counter() - domain_started)
                totals["pages"] += result.pages_fetched
                totals["failed"] += result.pages_failed
                totals["emails"] += sum(len(e.emails) for e in result.extractions)
                totals["people"] += sum(len(e.people) for e in result.extractions)
                totals["phones"] += sum(len(e.phones) for e in result.extractions)
                totals["links"] += len(result.crawled_urls)
                if result.pages_fetched:
                    totals["domains_ok"] += 1
                else:
                    totals["domains_failed"] += 1

            browser_pages = fetcher.browser_pages
            cpu = sampler.process.cpu_percent(None)

    elapsed = time.perf_counter() - started
    return {
        "batch_size": batch_size,
        "elapsed": elapsed,
        "seconds_per_domain": elapsed / max(1, len(domains)),
        "median_domain": statistics.median(per_domain) if per_domain else 0.0,
        "pages_per_min": (totals["pages"] / elapsed * 60) if elapsed else 0.0,
        "browser_pages": browser_pages,
        "peak_mb": sampler.peak_mb,
        "delta_mb": sampler.peak_mb - sampler.start_mb,
        "cpu_percent": cpu,
        **totals,
    }


def report(rows: list[dict], domains: int) -> None:
    control = next((r for r in rows if r["batch_size"] == 1), None)

    print("\n" + "=" * 100)
    print(f"BATCH-SIZE BENCHMARK  ({domains} domains)")
    print("=" * 100)
    header = (f"{'batch':>5} {'total s':>8} {'s/domain':>9} {'pages/min':>10} "
              f"{'pages':>6} {'failed':>7} {'emails':>7} {'people':>7} "
              f"{'browser':>8} {'peak MB':>8} {'vs b=1':>8}")
    print(header)
    print("-" * len(header))
    for row in rows:
        speedup = ""
        if control and control["elapsed"] and row["batch_size"] != 1:
            speedup = f"{control['elapsed'] / row['elapsed']:.2f}x"
        print(f"{row['batch_size']:>5} {row['elapsed']:>8.1f} {row['seconds_per_domain']:>9.1f} "
              f"{row['pages_per_min']:>10.1f} {row['pages']:>6} {row['failed']:>7} "
              f"{row['emails']:>7} {row['people']:>7} {row['browser_pages']:>8} "
              f"{row['peak_mb']:>8.0f} {speedup:>8}")

    if control:
        print("\nYield relative to the sequential control (batch=1):")
        for row in rows:
            if row["batch_size"] == 1:
                continue
            for field in ("pages", "emails", "people"):
                base = control[field]
                delta = row[field] - base
                pct = (delta / base * 100) if base else 0.0
                flag = "" if abs(pct) < 1 else ("  <-- CHANGED" if abs(pct) >= 5 else "")
                print(f"   batch={row['batch_size']:<3} {field:<8} "
                      f"{row[field]:>6} vs {base:<6} ({pct:+.1f}%){flag}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[1, 3, 5, 10])
    parser.add_argument("--domains", nargs="*", default=None)
    parser.add_argument("--limit-domains", type=int, default=20)
    parser.add_argument("--max-pages", type=int, default=6)
    parser.add_argument("--engine", default="httpx", choices=["httpx", "auto", "crawl4ai"])
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.ERROR,
                        format="%(levelname)s %(name)s | %(message)s")

    domains = (args.domains or DEFAULT_DOMAINS)[: args.limit_domains]
    settings = Settings(**{**base_settings.model_dump(),
                           "max_pages_per_domain": args.max_pages})

    print(f"engine={args.engine}  domains={len(domains)}  max_pages_per_domain={args.max_pages}")
    print(f"batch sizes: {args.sizes}")

    rows: list[dict] = []
    for size in args.sizes:
        crawl_config = CrawlConfig(engine=CrawlEngine(args.engine), batch_size=size)
        print(f"\n-> batch_size={size} ...", flush=True)
        row = await run_one(domains, size, settings, crawl_config, args.max_pages)
        rows.append(row)
        print(f"   {row['elapsed']:.1f}s  {row['pages']} pages  "
              f"{row['emails']} emails  {row['browser_pages']} browser  "
              f"peak {row['peak_mb']:.0f} MB", flush=True)

    report(rows, len(domains))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
