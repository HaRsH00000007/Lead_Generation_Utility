"""Directory feeder - the legacy discovery engine, as one source among many.

The original registry-mining engine is not thrown away; it becomes one feeder.
For verticals where a curated directory genuinely is the best source (bar
associations, professional bodies), it still contributes - it just no longer
carries the whole system on its back.

Given a query string it parses the intent, runs the engine's full discovery
pass (query expansion, source selection, scraping, profile resolution), and
emits the resolved company domains as candidates. A ``Fetcher`` is required at
runtime; tests inject a fake engine via ``engine_factory``.
"""

from __future__ import annotations

from typing import AsyncIterator

from app.discovery.engine import DiscoveryEngine
from app.discovery.query_parser import parse_query
from app.scraper.fetcher import Fetcher

from ..frontier import Candidate
from .base import Feeder


class DirectoryFeeder(Feeder):
    name = "directory"

    def __init__(self, fetcher: Fetcher | None = None, engine_factory=None):
        self._fetcher = fetcher
        self._engine_factory = engine_factory

    def available(self) -> bool:
        return True

    def handles(self, query: dict) -> bool:
        # Drives the legacy discovery engine from a search term, not a pattern.
        return bool(query.get("term") or query.get("query"))

    def _build_engine(self, fetcher: Fetcher, intent) -> DiscoveryEngine:
        if self._engine_factory is not None:
            return self._engine_factory(fetcher, intent)
        return DiscoveryEngine(fetcher, intent=intent)

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """``query`` = {"term": "law firms in chicago", ...}."""
        term = query.get("term", "") or query.get("query", "")
        if not term:
            return
        intent = parse_query(term)
        fetcher = self._fetcher or Fetcher()
        owns = self._fetcher is None
        if owns:
            await fetcher.start()
        try:
            engine = self._build_engine(fetcher, intent)
            outcome = await engine.discover(intent)
            batch: list[Candidate] = []
            for business in outcome.businesses:
                if not business.domain:
                    continue
                batch.append(Candidate(
                    url=business.website_url or f"https://{business.domain}",
                    source=self.name,
                    name=business.company_name,
                    industry=getattr(intent, "industry", "") or "",
                    city=business.city,
                ))
            if batch:
                yield batch
        finally:
            if owns:
                await fetcher.close()
