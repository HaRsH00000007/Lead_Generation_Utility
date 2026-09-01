"""The custom source-discovery engine.

    intent -> query expansion -> source selection -> entry URLs
           -> directory scraping (paginated) -> business candidates
           -> profile resolution -> company domains

No search engine is fetched at any point. Every page opened here belongs to a
source in the registry, reached through that source's own public URL shape, and
every fetch goes through the shared :class:`Fetcher` - so robots.txt, rate
limits, redirect caps and the SSRF guard all still apply. A source that
disallows automated access is recorded as blocked and skipped, never bypassed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..config import Settings, settings as default_settings
from ..scraper.fetcher import Fetcher
from ..scraper.validators import registrable_domain
from ..scrapers import build_scraper
from ..crawler.config import BrowserLane
from ..scraper.fetcher import browser_lane
from ..scrapers.profile_resolver import ProfileResolver
from .models import (
    BusinessCandidate,
    DiscoveryStats,
    QueryVariation,
    SourceType,
    StructuredIntent,
    merge_by_domain,
)
from .query_expander import expand
from .source_discovery import SourceTask, build_tasks, task_for_url
from .source_registry import SourceRegistry, default_registry
from .source_selector import ScoredSource, excluded_sources, select_sources

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryOutcome:
    """Everything one discovery run produced."""

    intent: StructuredIntent = field(default_factory=StructuredIntent)
    variations: list[QueryVariation] = field(default_factory=list)
    sources: list[ScoredSource] = field(default_factory=list)
    tasks: list[SourceTask] = field(default_factory=list)
    businesses: list[BusinessCandidate] = field(default_factory=list)
    #: (source_url, source_name, source_type, PageExtraction) for contacts
    #: printed on the listing pages themselves.
    page_extractions: list[tuple] = field(default_factory=list)
    #: (profile_url, source_name, company_domain, PageExtraction) for contacts
    #: printed on directory profile pages.
    profile_extractions: list[tuple] = field(default_factory=list)
    stats: DiscoveryStats = field(default_factory=DiscoveryStats)
    skipped_sources: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def domains(self) -> list[str]:
        """Unique company domains, best-relevance first."""
        ordered = sorted(self.businesses, key=lambda b: -b.relevance)
        seen: set[str] = set()
        out: list[str] = []
        for business in ordered:
            if business.domain and business.domain not in seen:
                seen.add(business.domain)
                out.append(business.domain)
        return out

    def as_dict(self) -> dict:
        return {
            "intent": self.intent.as_dict(),
            "queries": [v.query for v in self.variations],
            "sources": [s.as_dict() for s in self.sources],
            "stats": self.stats.as_dict(),
            "skipped_sources": list(self.skipped_sources),
            "notes": list(self.notes),
        }


class DiscoveryEngine:
    """Finds public sources for an intent and mines them for businesses."""

    def __init__(
        self,
        fetcher: Fetcher | None = None,
        *,
        config: Settings | None = None,
        registry: SourceRegistry | None = None,
        intent: StructuredIntent | None = None,
    ):
        # ``fetcher`` may be None when the engine is only used for :meth:`plan`,
        # which is entirely offline. :meth:`discover` requires a real one.
        self.fetcher = fetcher
        self.config = config or default_settings
        self.registry = registry or default_registry()
        self.intent = intent or StructuredIntent()

    # -- planning (no network) --------------------------------------------
    def plan(
        self,
        intent: StructuredIntent | None = None,
        *,
        max_sources: int | None = None,
        max_queries: int | None = None,
        max_pages_per_source: int | None = None,
    ) -> DiscoveryOutcome:
        """Work out what would be scanned, without fetching anything.

        Used by the preflight endpoint so the UI can show the plan - queries,
        sources, entry URLs - before a single request leaves the process.
        """
        intent = intent or self.intent
        outcome = DiscoveryOutcome(intent=intent)

        outcome.variations = expand(
            intent, limit=max_queries or self.config.discovery_max_queries
        )
        outcome.sources = select_sources(
            intent,
            registry=self.registry,
            limit=max_sources or self.config.discovery_max_sources,
        )
        outcome.tasks = build_tasks(
            outcome.sources,
            outcome.variations,
            intent,
            max_per_source=max(1, (max_pages_per_source or self.config.discovery_max_entry_urls)),
            limit=(max_sources or self.config.discovery_max_sources) * 4,
        )
        outcome.skipped_sources = excluded_sources(intent, registry=self.registry)

        outcome.stats.queries_generated = len(outcome.variations)
        outcome.stats.sources_selected = len(outcome.sources)

        if not outcome.sources:
            outcome.notes.append(
                "No registered public source matched this query. Add a directory you "
                "have verified is crawlable to backend/sources.json, or paste a "
                "directory URL directly."
            )
        return outcome

    # -- execution ---------------------------------------------------------
    async def discover(
        self,
        intent: StructuredIntent | None = None,
        *,
        max_sources: int | None = None,
        max_queries: int | None = None,
        max_pages_per_source: int | None = None,
        target_businesses: int | None = None,
        seed_urls: list[str] | None = None,
        on_progress=None,
        should_stop=None,
    ) -> DiscoveryOutcome:
        """Run the full discovery pass and return the businesses found."""
        if self.fetcher is None:
            raise RuntimeError("DiscoveryEngine.discover() needs a Fetcher; only plan() is offline.")
        intent = intent or self.intent
        outcome = self.plan(
            intent,
            max_sources=max_sources,
            max_queries=max_queries,
            max_pages_per_source=max_pages_per_source,
        )

        # A user-supplied seed page always outranks the registry: they told us
        # exactly where to look.
        for url in seed_urls or []:
            outcome.tasks.insert(0, task_for_url(url))

        if not outcome.tasks:
            return outcome

        target = target_businesses or self.config.discovery_target_businesses
        pages_per_source = max(1, max_pages_per_source or self.config.discovery_max_pages_per_source)

        found: dict[str, BusinessCandidate] = {}
        lock = asyncio.Lock()
        slots = asyncio.Semaphore(max(1, min(self.config.crawl_concurrency, 6)))

        async def run_task(task: SourceTask) -> None:
            async with slots:
                if should_stop is not None and should_stop():
                    return
                async with lock:
                    if len(found) >= target:
                        return

                scraper = build_scraper(
                    self.fetcher,
                    definition=task.definition,
                    config=self.config,
                    intent=intent,
                )
                result = await scraper.discover(
                    task.url, max_pages=pages_per_source, should_stop=should_stop
                )

                async with lock:
                    outcome.stats.sources_scanned += 1
                    outcome.stats.pages_processed += result.pages_processed
                    outcome.stats.businesses_discovered += len(result.businesses)
                    outcome.stats.record(task.source_name, outcome.stats.by_source,
                                         len(result.businesses))
                    if task.query:
                        outcome.stats.record(task.query, outcome.stats.by_query,
                                             len(result.businesses))
                    if result.blocked:
                        outcome.stats.blocked_sources += 1
                        outcome.skipped_sources.append({
                            "name": task.source_name,
                            "reason": "blocked",
                            "detail": f"{task.url} returned {result.error}. Not bypassed.",
                        })
                    elif result.error and not result.businesses:
                        outcome.stats.failed_sources += 1

                    for business in result.businesses:
                        self._absorb(found, business, task)
                    for extraction in result.extractions:
                        outcome.page_extractions.append(
                            (task.url, task.source_name, task.source_type, extraction)
                        )

                    outcome.stats.unique_businesses = len(found)
                    outcome.stats.unique_domains = len({b.domain for b in found.values() if b.domain})

                if on_progress is not None:
                    await _call(on_progress, outcome.stats)

        # ``return_exceptions=True`` keeps one broken task from cancelling the
        # rest, but the exceptions it collects must not vanish: each one is a
        # source that produced nothing, and the operator needs to see which
        # and why.
        results = await asyncio.gather(
            *(run_task(task) for task in outcome.tasks), return_exceptions=True
        )
        for task, task_result in zip(outcome.tasks, results):
            if isinstance(task_result, BaseException):
                logger.error(
                    "discovery.task_failed source=%s url=%s error=%s: %s",
                    task.source_name, task.url,
                    type(task_result).__name__, task_result,
                )
                outcome.stats.failed_sources += 1

        businesses = list(found.values())
        if should_stop is None or not should_stop():
            businesses = await self._resolve_profiles(
                businesses, intent, target=target, should_stop=should_stop, outcome=outcome
            )

        # Two directories listing the same firm are two candidates until their
        # profiles resolve to the same domain, so the merge has to happen here
        # rather than during collection.
        businesses = merge_by_domain(businesses)
        businesses.sort(key=lambda b: (-b.relevance, b.company_name.lower()))
        outcome.businesses = businesses
        outcome.stats.unique_businesses = len(businesses)
        outcome.stats.unique_domains = len({b.domain for b in businesses if b.domain})
        outcome.stats.relevant_domains = len(
            {b.domain for b in businesses
             if b.domain and b.relevance >= self.config.min_domain_relevance}
        )

        self._add_notes(outcome)
        if on_progress is not None:
            await _call(on_progress, outcome.stats)
        return outcome

    # -- profile resolution ------------------------------------------------
    async def _resolve_profiles(
        self,
        businesses: list[BusinessCandidate],
        intent: StructuredIntent,
        *,
        target: int,
        should_stop=None,
        outcome: DiscoveryOutcome | None = None,
    ) -> list[BusinessCandidate]:
        """Open profile pages for listings that gave us no website.

        A directory listing usually links only to its own profile page; the
        company's real domain lives one hop further in. That hop is where most
        of the crawlable domains come from, so it is worth the fetches - but it
        is bounded, and only ever taken for listings that need it.
        """
        eligible = [
            b for b in businesses
            if not b.domain and b.profile_url and b.relevance >= self.config.min_domain_relevance
        ]
        if not eligible:
            return businesses

        budget = min(
            len(eligible),
            self.config.discovery_max_profile_fetches,
            max(self.config.discovery_max_profile_fetches // 4, target * 2),
        )

        resolver = ProfileResolver(self.fetcher, config=self.config, intent=intent)
        # Discovery owns this stage too, so it has to switch lanes explicitly:
        # the caller wrapped the whole discover() call as directory work, and
        # profile pages billed to the listing budget is precisely the failure
        # the per-stage budgets exist to prevent.
        with browser_lane(BrowserLane.PROFILE):
            resolved = await resolver.resolve_many(
                eligible, limit=budget, should_stop=should_stop
            )

        if outcome is not None:
            outcome.stats.profiles_discovered = len(eligible)
            outcome.stats.profiles_fetched = sum(1 for r in resolved if r.fetched)
            outcome.stats.profiles_resolved = sum(1 for r in resolved if r.resolved)
            # A profile answered from the cache was neither fetched nor failed.
            # Counting cache hits as failures made a fully successful rerun
            # read as "737 profiles failed".
            outcome.stats.profiles_failed = sum(
                1 for r in resolved if not r.fetched and not r.from_cache
            )
            for entry in resolved:
                if entry.resolved and entry.extraction is not None:
                    outcome.profile_extractions.append(
                        (entry.profile_url, entry.source_name, entry.domain, entry.extraction)
                    )
            if len(eligible) > budget:
                outcome.notes.append(
                    f"{len(eligible) - budget} directory profile(s) were left unopened by the "
                    f"{self.config.discovery_max_profile_fetches}-profile budget for this run."
                )

        return businesses

    # -- bookkeeping -------------------------------------------------------
    def _absorb(
        self,
        found: dict[str, BusinessCandidate],
        business: BusinessCandidate,
        task: SourceTask,
    ) -> None:
        """Merge one candidate into the run-wide set, keyed on identity."""
        if not business.source_url:
            business.source_url = task.url
        if not business.source_name:
            business.source_name = task.source_name
        if business.source_type is SourceType.UNKNOWN:
            business.source_type = task.source_type
        if business.website_url and not business.domain:
            business.domain = registrable_domain(business.website_url)

        key = business.key()
        if not key:
            return

        existing = found.get(key)
        if existing is None:
            found[key] = business
            return

        for name in ("company_name", "profile_url", "website_url", "domain", "phone",
                     "address", "city", "state", "country", "postal_code",
                     "category", "description"):
            if not getattr(existing, name) and getattr(business, name):
                setattr(existing, name, getattr(business, name))
        # Being listed by two independent sources is corroboration.
        if business.relevance > existing.relevance:
            existing.relevance = business.relevance
            existing.relevance_reasons = business.relevance_reasons
        if business.source_name and business.source_name != existing.source_name:
            existing.relevance = min(100, existing.relevance + 5)
            existing.relevance_reasons.append(f"also_listed_by:{business.source_name}")

    def _add_notes(self, outcome: DiscoveryOutcome) -> None:
        stats = outcome.stats
        if stats.blocked_sources:
            outcome.notes.append(
                f"{stats.blocked_sources} source(s) disallowed automated access and were "
                "skipped. This tool does not bypass robots.txt or bot protection."
            )
        if stats.sources_scanned and not stats.businesses_discovered:
            outcome.notes.append(
                "The selected sources were reachable but exposed no business listings "
                "to a non-browser client."
            )
        without_domain = sum(1 for b in outcome.businesses if not b.domain)
        if without_domain:
            outcome.notes.append(
                f"{without_domain} listing(s) published no company website, so they "
                "cannot be crawled for contacts."
            )


async def _call(callback, *args) -> None:
    outcome = callback(*args)
    if asyncio.iscoroutine(outcome):
        await outcome


__all__ = ["DiscoveryEngine", "DiscoveryOutcome"]
