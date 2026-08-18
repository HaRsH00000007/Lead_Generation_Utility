"""Scraper for a public page we know nothing about in advance.

This is the safety net: whatever the user pasted, or whatever a source's home
page turned out to be, this scraper reads it without assuming a shape. It runs
the directory reader first and always adds the outbound-link pass, so a page
that is half article and half listing contributes both.
"""

from __future__ import annotations

from ..discovery.models import BusinessCandidate, ScraperType
from ..scraper.parser import ParsedPage
from ..scraper.source_analyzer import classify_source
from ..constants import SourceType as PageSourceType
from .directory import DirectoryScraper
from .listing import ListingScraper


class GenericPublicPageScraper(DirectoryScraper):
    """Read any public page for businesses, adapting to what it turns out to be."""

    scraper_type = ScraperType.GENERIC

    def parse_listing(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        classification = classify_source(url, page)

        # A page about one organisation yields one good record, not a hundred
        # noisy ones scraped from its navigation.
        if classification.source_type is PageSourceType.COMPANY_WEBSITE:
            profile = ListingScraper(
                self.fetcher,
                config=self.config,
                definition=self.definition,
                intent=self.intent,
            ).parse_profile(page, url)
            return [profile] if profile is not None else []

        found: dict[str, BusinessCandidate] = {}
        for candidate in self._from_structured_data(page, url):
            self._merge(found, candidate)
        for candidate in self._from_cards(page, url):
            self._merge(found, candidate)
        # Unlike DirectoryScraper this runs unconditionally: on an unknown page
        # the cards may be navigation and the links may be the real listing.
        for candidate in self._from_links(page, url):
            self._merge(found, candidate)

        return list(found.values())


__all__ = ["GenericPublicPageScraper"]
