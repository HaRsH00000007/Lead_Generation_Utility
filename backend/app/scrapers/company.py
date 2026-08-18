"""Scraper for a company's own website.

Once discovery has produced a company domain, this is what walks it: home,
about, contact, team, people, professionals, attorneys, leadership, locations -
and extracts every public contact it finds, not just the first one.

It is a thin, explicit wrapper over the existing multi-page crawler so that
discovery-mode runs and direct-URL runs share exactly one crawl implementation.
"""

from __future__ import annotations

from ..config import Settings, settings as default_settings
from ..discovery.models import ScraperType, StructuredIntent
from ..scraper.crawler import DomainCrawlResult, crawl_domain
from ..scraper.fetcher import Fetcher
from ..scraper.links import Candidate
from ..scraper.source_analyzer import SearchIntent

# The paths worth trying on any company site, in priority order. The crawler
# already seeds these; they are named here so the intent of this class is
# readable without opening links.py.
COMPANY_PAGE_PATHS: tuple[str, ...] = (
    "/", "/about", "/about-us", "/contact", "/contact-us", "/team",
    "/our-team", "/people", "/our-people", "/professionals", "/partners",
    "/leadership", "/attorneys", "/lawyers", "/staff", "/locations",
)


class CompanyWebsiteScraper:
    """Crawl one company domain and return every contact page it exposed."""

    scraper_type = ScraperType.COMPANY

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        config: Settings | None = None,
        intent: StructuredIntent | None = None,
    ):
        self.fetcher = fetcher
        self.config = config or default_settings
        self.intent = intent or StructuredIntent()

    async def crawl(
        self,
        domain: str,
        seeds: list[Candidate] | list[str] | None = None,
        *,
        max_pages: int | None = None,
        budget=None,
        should_stop=None,
        discovered_from: str = "",
    ) -> DomainCrawlResult:
        """Walk the domain's contact-bearing pages.

        ``budget`` is the shared, run-wide page allowance; ``should_stop`` lets
        a cancelled job abort part-way through a domain.
        """
        return await crawl_domain(
            self.fetcher,
            domain,
            seeds or [],
            config=self.config,
            intent=self._legacy_intent(),
            max_pages=max_pages if max_pages is not None else self.config.max_pages_per_domain,
            budget=budget,
            should_stop=should_stop,
            discovered_from=discovered_from,
        )

    def _legacy_intent(self) -> SearchIntent:
        """Adapt a StructuredIntent to the crawler's SearchIntent."""
        return SearchIntent(
            raw_query=self.intent.raw_query,
            keywords=list(self.intent.keywords),
            industry=self.intent.industry,
            business_type=self.intent.business_type,
            location=self.intent.location,
            city=self.intent.city,
            state=self.intent.state,
            category=self.intent.business_type or self.intent.service,
            confidence=self.intent.confidence,
        )


__all__ = ["COMPANY_PAGE_PATHS", "CompanyWebsiteScraper"]
