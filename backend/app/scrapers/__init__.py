"""Source-specific scrapers and the factory that picks one.

There is no single giant scraper. Each shape of page has its own reader, all
sharing :class:`BaseScraper`'s fetch/paginate loop:

===========================  ==================================================
``DirectoryScraper``         many businesses, one card each
``ListingScraper``           one business, described in depth (a profile page)
``CompanyWebsiteScraper``    a company's own site, walked for contacts
``GenericPublicPageScraper`` anything else - the safety net
===========================  ==================================================

A source in the registry names the scraper it needs via ``scraper_type``. To
add source-specific behaviour, subclass the closest scraper, override
``parse_listing``, and register it with :func:`register_scraper` under the
source's name; the factory prefers a name match over the generic type match.
"""

from __future__ import annotations

from ..discovery.models import ScraperType, SourceDefinition
from .base import BaseScraper
from .company import CompanyWebsiteScraper
from .directory import DirectoryScraper
from .generic import GenericPublicPageScraper
from .listing import ListingScraper

# scraper_type -> implementation
_BY_TYPE: dict[ScraperType, type[BaseScraper]] = {
    ScraperType.DIRECTORY: DirectoryScraper,
    ScraperType.LISTING: ListingScraper,
    ScraperType.GENERIC: GenericPublicPageScraper,
}

# lower-cased source name -> implementation, for per-source overrides
_BY_SOURCE_NAME: dict[str, type[BaseScraper]] = {}


def register_scraper(source_name: str, scraper_cls: type[BaseScraper]) -> None:
    """Bind a scraper class to one named source, overriding its type default."""
    _BY_SOURCE_NAME[(source_name or "").strip().lower()] = scraper_cls


def scraper_class_for(definition: SourceDefinition | None) -> type[BaseScraper]:
    """The scraper class that should read this source."""
    if definition is None:
        return GenericPublicPageScraper
    override = _BY_SOURCE_NAME.get(definition.name.strip().lower())
    if override is not None:
        return override
    return _BY_TYPE.get(definition.scraper_type, GenericPublicPageScraper)


def build_scraper(fetcher, *, definition=None, config=None, intent=None) -> BaseScraper:
    """Instantiate the right scraper for a source."""
    return scraper_class_for(definition)(
        fetcher, config=config, definition=definition, intent=intent
    )


__all__ = [
    "BaseScraper",
    "CompanyWebsiteScraper",
    "DirectoryScraper",
    "GenericPublicPageScraper",
    "ListingScraper",
    "build_scraper",
    "register_scraper",
    "scraper_class_for",
]
