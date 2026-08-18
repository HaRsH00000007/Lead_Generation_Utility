"""Turn (source, query) pairs into concrete, fetchable entry URLs.

This is the step that decides *which page of a directory we actually open*.
A source declares how it can be entered - a search template, a category
template, or neither - and this module fills those templates in from the
expanded queries, safely encoding everything the user typed.

No search engine is involved. Every URL produced here belongs to a source the
registry already lists, and is built from that source's own public URL shape.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, quote_plus

from ..scraper.validators import UrlValidationError, normalize_input_url
from .models import QueryVariation, ScraperType, SourceDefinition, SourceType, StructuredIntent
from .source_selector import ScoredSource

_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(slots=True)
class SourceTask:
    """One page to open on one source, with the query that produced it."""

    url: str
    source_name: str
    source_type: SourceType = SourceType.UNKNOWN
    scraper_type: ScraperType = ScraperType.GENERIC
    query: str = ""
    query_kind: str = ""
    priority: int = 50
    definition: SourceDefinition | None = None
    reasons: list[str] = field(default_factory=list)

    def key(self) -> str:
        return self.url.rstrip("/").lower()

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "source_name": self.source_name,
            "source_type": self.source_type.value,
            "scraper_type": self.scraper_type.value,
            "query": self.query,
            "query_kind": self.query_kind,
            "priority": self.priority,
        }


def slugify(value: str) -> str:
    """'Law Firms in New York City' -> 'law-firms-in-new-york-city'."""
    return _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")


def fill_template(template: str, source: SourceDefinition, **values: str) -> str:
    """Substitute {base}/{query}/{city}/{state}/{page} into a URL template.

    Each placeholder is encoded for the position it appears in: path segments
    get ``quote`` (so a slash in the query cannot escape the path), query
    strings get ``quote_plus``. An unfilled placeholder yields an empty string
    rather than a literal '{city}' in the URL.
    """
    if not template:
        return ""

    base = source.base_url.rstrip("/")
    out = template.replace("{base}", base)

    for name in ("query", "city", "state", "page"):
        token = "{" + name + "}"
        if token not in out:
            continue
        raw = (values.get(name) or "").strip()
        # Decide encoding by where the placeholder sits in the template.
        before = out.split(token, 1)[0]
        in_query_string = "?" in before
        if name == "query" and not in_query_string:
            encoded = quote(slugify(raw), safe="")
        elif in_query_string:
            encoded = quote_plus(raw)
        else:
            encoded = quote(slugify(raw), safe="")
        out = out.replace(token, encoded)

    # A template whose optional parameters were all blank can end up with
    # empty query values; harmless, but tidy them for readability and dedupe.
    out = re.sub(r"([?&])[^=&]+=(?=&|$)", r"\1", out)
    out = re.sub(r"[?&]+$", "", out)
    out = re.sub(r"&{2,}", "&", out).replace("?&", "?")
    return out


def entry_urls_for(
    scored: ScoredSource,
    variations: list[QueryVariation],
    intent: StructuredIntent,
    *,
    max_per_source: int = 4,
) -> list[SourceTask]:
    """Concrete pages to open on one source, best first.

    Preference order:

    1. The source's own search URL, aimed at each query variation.
    2. Its category/listing page, optionally location-qualified.
    3. Its home page, as a last resort, so an untemplated source still
       contributes something rather than being silently skipped.
    """
    source = scored.definition
    tasks: list[SourceTask] = []
    seen: set[str] = set()

    def add(url: str, *, query: str = "", kind: str = "", bonus: int = 0) -> None:
        if not url or len(tasks) >= max_per_source:
            return
        try:
            url = normalize_input_url(url)
        except UrlValidationError:
            return
        key = url.rstrip("/").lower()
        if key in seen:
            return
        seen.add(key)
        tasks.append(
            SourceTask(
                url=url,
                source_name=source.name,
                source_type=source.source_type,
                scraper_type=source.scraper_type,
                query=query,
                query_kind=kind,
                priority=max(0, min(100, scored.score + bonus)),
                definition=source,
                reasons=list(scored.reasons),
            )
        )

    city = intent.city or ""
    state = intent.state or ""

    # 1. Search entry points.
    if source.supports_search and source.search_url_template:
        for variation in variations[:max_per_source]:
            add(
                fill_template(
                    source.search_url_template,
                    source,
                    query=variation.query,
                    city=variation.city or city,
                    state=state,
                ),
                query=variation.query,
                kind=variation.kind,
                bonus=10,
            )

    # 2. Category / listing entry point.
    if source.category_url_template:
        add(
            fill_template(source.category_url_template, source, city=city, state=state),
            query=intent.raw_query,
            kind="category",
            bonus=5,
        )

    # 3. Home page fallback.
    add(source.base_url, query=intent.raw_query, kind="home")

    return tasks


def build_tasks(
    sources: list[ScoredSource],
    variations: list[QueryVariation],
    intent: StructuredIntent,
    *,
    max_per_source: int = 4,
    limit: int = 40,
) -> list[SourceTask]:
    """Entry URLs across every selected source, interleaved by priority.

    Interleaving matters: opening four pages of the top source before touching
    the second one makes a cancelled or budget-capped run depend entirely on
    whether that single source happened to work.
    """
    per_source = [
        entry_urls_for(scored, variations, intent, max_per_source=max_per_source)
        for scored in sources
    ]

    interleaved: list[SourceTask] = []
    for round_index in range(max_per_source):
        for tasks in per_source:
            if round_index < len(tasks):
                interleaved.append(tasks[round_index])

    interleaved.sort(key=lambda t: -t.priority)
    return interleaved[:limit]


def task_for_url(url: str, *, source_name: str = "", priority: int = 100) -> SourceTask:
    """Wrap a user-supplied URL as a task, for direct-URL and seed-page runs."""
    from ..scraper.validators import registrable_domain

    return SourceTask(
        url=url,
        source_name=source_name or registrable_domain(url) or "User supplied",
        source_type=SourceType.USER_SUPPLIED,
        scraper_type=ScraperType.GENERIC,
        priority=priority,
        reasons=["user_supplied"],
    )


__all__ = [
    "SourceTask",
    "build_tasks",
    "entry_urls_for",
    "fill_template",
    "slugify",
    "task_for_url",
]
