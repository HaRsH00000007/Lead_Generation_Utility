"""Query-matrix generator: turn parameters into the millions of SERP queries.

A single Google query returns at most ~100 results, so breadth does not come
from paging forever - it comes from the *number* of queries. This module takes
the parameters (service terms x places x modifiers) and emits their cartesian
product as the exact ``{term, location, industry}`` dicts the ``SerpFeeder``
consumes. Feed the result to ``pipeline.cli discover`` with a SERP-API key set.

Scale is set by the place list: a few hundred cities gives tens of thousands of
queries; the full US ZIP list (~40k) times the term/modifier lists reaches the
millions. Places can be supplied from a file (one per line) for that scale.

Nothing here calls the network or costs anything - it only builds the work list.
The SERP spend happens later, per query, when the feeder runs.
"""

from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path
from typing import Iterator

# A compact, editable starter set. For real volume, pass --places-file with a
# large city/ZIP list; these are only the default when none is given.
ACCOUNTING_TERMS = [
    "accounting firms", "CPA firms", "certified public accountants",
    "bookkeeping services", "tax preparation", "tax advisors",
    "payroll services", "audit firms", "forensic accounting",
    "outsourced accounting", "small business accountants", "tax consultants",
]

MODIFIERS = ["", "near me", "for small business", "for startups", "reviews",
             "best", "top rated", "local"]

DEFAULT_US_CITIES = [
    "New York NY", "Los Angeles CA", "Chicago IL", "Houston TX", "Phoenix AZ",
    "Philadelphia PA", "San Antonio TX", "San Diego CA", "Dallas TX",
    "San Jose CA", "Austin TX", "Jacksonville FL", "Fort Worth TX",
    "Columbus OH", "Charlotte NC", "Indianapolis IN", "San Francisco CA",
    "Seattle WA", "Denver CO", "Boston MA", "Nashville TN", "Portland OR",
    "Las Vegas NV", "Atlanta GA", "Miami FL", "Minneapolis MN", "Tampa FL",
    "Orlando FL", "St. Louis MO", "Pittsburgh PA", "Cincinnati OH",
    "Kansas City MO", "Cleveland OH", "Sacramento CA", "Salt Lake City UT",
]


def _places(places_file: str | None) -> list[str]:
    if not places_file:
        return DEFAULT_US_CITIES
    lines = Path(places_file).read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


def generate(terms: list[str], places: list[str], modifiers: list[str],
             industry: str, limit: int | None = None) -> Iterator[dict]:
    """Yield SerpFeeder query dicts for term x place x modifier, deduped.

    The term carries the modifier ("CPA firms near me"); the place is a
    separate field so the SERP API can geo-target it. Duplicate (term, place)
    pairs collapse so a blank modifier does not repeat a non-blank one.
    """
    seen: set[tuple[str, str]] = set()
    count = 0
    for place, term, mod in product(places, terms, modifiers):
        phrase = f"{term} {mod}".strip()
        key = (phrase.lower(), place.lower())
        if key in seen:
            continue
        seen.add(key)
        yield {"term": phrase, "location": place, "industry": industry}
        count += 1
        if limit and count >= limit:
            return


def build_spec(terms, places, modifiers, industry, limit=None) -> dict:
    """A full discover() spec: the SERP feeder plus the generated queries."""
    return {
        "feeders": [{"name": "serp"}],
        "queries": list(generate(terms, places, modifiers, industry, limit)),
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="pipeline.query_matrix")
    p.add_argument("--industry", default="accounting")
    p.add_argument("--places-file", default=None,
                   help="one place per line (city or ZIP); default = starter US cities")
    p.add_argument("--out", required=True, help="write the discover() spec here")
    p.add_argument("--limit", type=int, default=None, help="cap the query count")
    p.add_argument("--no-modifiers", action="store_true",
                   help="terms x places only (smaller, cheaper matrix)")
    args = p.parse_args(argv)

    mods = [""] if args.no_modifiers else MODIFIERS
    spec = build_spec(ACCOUNTING_TERMS, _places(args.places_file), mods,
                      args.industry, args.limit)
    Path(args.out).write_text(json.dumps(spec, indent=2), encoding="utf-8")
    n = len(spec["queries"])
    est_lo, est_hi = n * 0.5 / 1000, n * 3.0 / 1000
    print(f"wrote {n:,} queries -> {args.out}")
    print(f"estimated SERP-API cost at 1 search each: ${est_lo:,.0f}-${est_hi:,.0f} "
          f"(@ $0.50-$3.00 / 1,000)")


if __name__ == "__main__":
    main()
