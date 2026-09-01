"""Operator entry point for the pipeline.

    python -m pipeline.cli init
    python -m pipeline.cli discover --queries queries.json
    python -m pipeline.cli work --seconds 3600
    python -m pipeline.cli drain
    python -m pipeline.cli status
    python -m pipeline.cli export --companies companies.csv --contacts contacts.csv

``discover`` reads a JSON file describing which feeders to run over which
queries; every feeder that lacks its credentials is skipped with a note, so the
same config runs whether or not the paid sources are configured.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys

from .db import init_db
from .export import export_companies, export_contacts
from .metrics import snapshot, source_ledger
from .orchestrator import drain_once, run_discovery, run_workers


def _build_feeders(spec: dict) -> list:
    """Instantiate feeders named in the config, skipping unavailable ones."""
    from .feeders import (
        CommonCrawlColumnarFeeder, CommonCrawlFeeder, DirectoryFeeder,
        RegistryFeeder, SerpFeeder,
    )
    from .feeders.base import FeederUnavailable

    registry = {
        "common_crawl": lambda cfg: CommonCrawlFeeder(),
        "common_crawl_columnar": lambda cfg: CommonCrawlColumnarFeeder(),
        "serp": lambda cfg: SerpFeeder(),
        "directory": lambda cfg: DirectoryFeeder(),
        "registry": lambda cfg: RegistryFeeder(cfg["seed_file"],
                                               cfg.get("label", "registry")),
    }
    feeders = []
    for entry in spec.get("feeders", []):
        name = entry.get("name")
        factory = registry.get(name)
        if factory is None:
            print(f"  ! unknown feeder '{name}', skipping", file=sys.stderr)
            continue
        try:
            feeder = factory(entry)
            if feeder.available():
                feeders.append(feeder)
                print(f"  + {name} ready")
            else:
                print(f"  - {name} unavailable (not configured), skipping")
        except FeederUnavailable as exc:
            print(f"  - {name} unavailable: {exc}")
    return feeders


def _cmd_init(_args) -> None:
    init_db()
    print("pipeline database initialised")


def _cmd_discover(args) -> None:
    init_db()
    spec = json.loads(open(args.queries, encoding="utf-8").read())
    print("feeders:")
    feeders = _build_feeders(spec)
    queries = spec.get("queries", [])
    if not feeders:
        print("no feeders available; nothing to discover")
        return
    result = asyncio.run(run_discovery(feeders, queries))
    print(f"discovery: +{result.accepted} new, {result.refreshed} refreshed, "
          f"{result.duplicates} dup, {result.rejected} rejected")


def _cmd_work(args) -> None:
    init_db()
    stop = asyncio.Event()

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # pragma: no cover - Windows
                pass
        if args.seconds:
            loop.call_later(args.seconds, stop.set)
        await run_workers(stop, crawl_workers=args.crawl_workers,
                          quality_workers=args.quality_workers)

    asyncio.run(_run())
    print("workers stopped")


def _cmd_drain(_args) -> None:
    init_db()
    result = asyncio.run(drain_once())
    print(f"drained: {result['crawled']} domains crawled, "
          f"{result['stored']} contacts stored")


def _cmd_status(_args) -> None:
    init_db()
    snap = snapshot()
    print(json.dumps(snap, indent=2, default=str))
    print("\nsource ledger:")
    for row in source_ledger():
        print(f"  {row['source']:16} accepted={row['accepted']:>8} "
              f"contacts={row['contacts_yielded']:>8} "
              f"${row['usd_per_1k_companies']}/1k")


def _cmd_export(args) -> None:
    init_db()
    if args.companies:
        n = export_companies(args.companies, us_only=args.us_only)
        print(f"exported {n} companies -> {args.companies}")
    if args.contacts:
        n = export_contacts(args.contacts, us_only=args.us_only)
        print(f"exported {n} contacts -> {args.contacts}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=_cmd_init)

    p_disc = sub.add_parser("discover")
    p_disc.add_argument("--queries", required=True, help="JSON feeders+queries spec")
    p_disc.set_defaults(func=_cmd_discover)

    p_work = sub.add_parser("work")
    p_work.add_argument("--seconds", type=int, default=0, help="0 = run until signalled")
    p_work.add_argument("--crawl-workers", type=int, default=None, dest="crawl_workers")
    p_work.add_argument("--quality-workers", type=int, default=None, dest="quality_workers")
    p_work.set_defaults(func=_cmd_work)

    sub.add_parser("drain").set_defaults(func=_cmd_drain)
    sub.add_parser("status").set_defaults(func=_cmd_status)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--companies")
    p_exp.add_argument("--contacts")
    p_exp.add_argument("--us-only", action="store_true", dest="us_only",
                       help="restrict output to US-published companies")
    p_exp.set_defaults(func=_cmd_export)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
