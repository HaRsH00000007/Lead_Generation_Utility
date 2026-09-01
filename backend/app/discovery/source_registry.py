"""The registry of public sources the discovery engine knows how to mine.

A "source" is a publicly accessible page or site that *lists businesses* -
a directory, a professional association's member list, a chamber of commerce,
a ranking article. The registry is deliberately data, not code: every entry is
a :class:`SourceDefinition`, and operators can add, disable or correct entries
through a JSON file without touching Python.

Honesty about coverage
----------------------
The built-in list below is a **seed**, not a guarantee. Whether any given
source actually yields data depends on that site's robots.txt and markup, both
of which change. Sources that disallow automated access are skipped by the
fetcher and reported as blocked - never bypassed. Entries known to serve
anti-bot interstitials ship ``enabled=False`` with a note explaining why, so
the engine does not waste budget on them.

The JSON override file (``backend/sources.json`` by default) is the supported
way to grow coverage: add the directories you have verified are crawlable.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

from .models import AccessMode, ScraperType, SourceDefinition, SourceType

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_SOURCES_FILE = BACKEND_ROOT / "sources.json"


# ---------------------------------------------------------------------------
# Built-in seed sources
# ---------------------------------------------------------------------------
#
# Template placeholders: {base} {query} {city} {state} {page}
# Anything a source does not support is simply left blank.

BUILTIN_SOURCES: tuple[SourceDefinition, ...] = (
    # --- legal -----------------------------------------------------------
    SourceDefinition(
        name="Chambers Associate",
        base_url="https://www.chambers-associate.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("legal",),
        regions=("US",),
        supports_search=False,
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/law-firms",
        priority=80,
        notes="Ranking and profile pages for US law firms.",
    ),
    SourceDefinition(
        name="American Bar Association",
        base_url="https://www.americanbar.org",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("legal",),
        regions=("US",),
        supports_pagination=True,
        category_url_template="{base}/groups",
        priority=60,
        notes="Section and committee pages list member firms and officers.",
    ),
    SourceDefinition(
        name="National Association of Bar Executives",
        base_url="https://www.nabenet.org",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("legal",),
        regions=("US",),
        priority=55,
    ),
    SourceDefinition(
        name="Law Society of England and Wales",
        base_url="https://solicitors.lawsociety.org.uk",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("legal",),
        regions=("GB",),
        supports_search=True,
        supports_location=True,
        search_url_template="{base}/search/results?Pro=False&Type=1&Name={query}&Location={city}",
        priority=65,
    ),

    # --- accounting / finance -------------------------------------------
    SourceDefinition(
        name="AICPA Firm Directory",
        base_url="https://www.aicpa-cima.com",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance"),
        regions=("US",),
        priority=55,
    ),
    SourceDefinition(
        name="ICAEW Business Advice Service",
        base_url="https://find.icaew.com",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting",),
        regions=("GB",),
        supports_search=True,
        supports_location=True,
        search_url_template="{base}/?location={city}&query={query}",
        priority=60,
    ),

    # --- healthcare ------------------------------------------------------
    SourceDefinition(
        name="American Dental Association Find-a-Dentist",
        base_url="https://findadentist.ada.org",
        source_type=SourceType.ASSOCIATION_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("healthcare",),
        regions=("US",),
        # No public search URL we can build; the claim was unusable.
        supports_search=False,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        priority=55,
    ),
    SourceDefinition(
        name="NHS Find Services",
        base_url="https://www.nhs.uk/service-search",
        source_type=SourceType.GOVERNMENT_REGISTRY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("healthcare",),
        regions=("GB",),
        # No public search URL we can build; the claim was unusable.
        supports_search=False,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        priority=60,
    ),

    # --- general business / chambers -------------------------------------
    SourceDefinition(
        name="US Chamber of Commerce Directory",
        base_url="https://www.uschamber.com",
        source_type=SourceType.CHAMBER_OF_COMMERCE,
        scraper_type=ScraperType.DIRECTORY,
        categories=(),
        regions=("US",),
        supports_pagination=True,
        category_url_template="{base}/co/chambers",
        priority=50,
        notes="Gateway to local chambers, whose member lists are public.",
    ),
    SourceDefinition(
        name="British Chambers of Commerce",
        base_url="https://www.britishchambers.org.uk",
        source_type=SourceType.CHAMBER_OF_COMMERCE,
        scraper_type=ScraperType.DIRECTORY,
        categories=(),
        regions=("GB",),
        priority=50,
    ),
    SourceDefinition(
        name="Europages",
        base_url="https://www.europages.co.uk",
        source_type=SourceType.BUSINESS_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=(),
        regions=("GB", "DE", "FR", "ES", "IT", "NL"),
        supports_search=True,
        supports_pagination=True,
        search_url_template="{base}/companies/{query}.html",
        priority=45,
    ),

    # --- technology / marketing ------------------------------------------
    SourceDefinition(
        name="Clutch",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("marketing", "technology", "consulting"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        enabled=False,
        access_mode=AccessMode.UNAVAILABLE,
        notes="Serves an anti-bot interstitial to non-browser clients. Disabled "
              "rather than bypassed. Enable only if you have permission and a "
              "compliant access method.",
    ),
    SourceDefinition(
        name="GoodFirms",
        base_url="https://www.goodfirms.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("marketing", "technology"),
        supports_pagination=True,
        priority=40,
    ),

    # --- accounting -------------------------------------------------------
    SourceDefinition(
        name="CPA Directory",
        base_url="https://www.cpadirectory.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance"),
        regions=("US",),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/cpa-firms",
        priority=75,
        notes="Public CPA firm listings.",
    ),
    SourceDefinition(
        name="Accounting Today Top Firms",
        base_url="https://www.accountingtoday.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance"),
        regions=("US",),
        supports_pagination=True,
        category_url_template="{base}/data/top-100-firms",
        priority=70,
        notes="Top accounting firm listings.",
    ),
    SourceDefinition(
        name="Clutch - Accounting",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance"),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/accounting",
        access_mode=AccessMode.BROWSER,
        priority=85,
        notes="Static accounting firm listings; profiles resolve to company sites.",
    ),
    SourceDefinition(
        name="Clutch - Financial Advisory",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance", "consulting"),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        category_url_template="{base}/financial-services",
        access_mode=AccessMode.BROWSER,
        priority=70,
        enabled=False,
        notes="Measured 2026-08-21: Clutch returns HTTP 403 over plain HTTP and "
              "the browser render also failed (see the sibling Clutch entries in "
              "sources.json). Disabled to stop it consuming browser budget for "
              "nothing. Re-enable only with a compliant access method.",
    ),

    # --- recruitment / staffing / RPO -------------------------------------
    SourceDefinition(
        name="Clutch - Staffing",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/staffing",
        access_mode=AccessMode.BROWSER,
        priority=90,
        notes="Staffing agencies, browser-rendered, profile links resolve.",
    ),
    SourceDefinition(
        name="Clutch - Recruiting",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/recruiting",
        access_mode=AccessMode.BROWSER,
        priority=90,
        notes="Recruitment agencies and RPO firms, browser-rendered.",
    ),
    SourceDefinition(
        name="Clutch - HR Services",
        base_url="https://clutch.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment", "consulting"),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        category_url_template="{base}/hr",
        access_mode=AccessMode.BROWSER,
        priority=75,
        enabled=False,
        notes="Measured 2026-08-21: Clutch returns HTTP 403 over plain HTTP and "
              "the browser render also failed (see the sibling Clutch entries in "
              "sources.json). Disabled to stop it consuming browser budget for "
              "nothing. Re-enable only with a compliant access method.",
    ),
    SourceDefinition(
        name="GoodFirms - HR & Staffing",
        base_url="https://www.goodfirms.co",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        category_url_template="{base}/hr-recruiting-agencies",
        access_mode=AccessMode.BROWSER,
        priority=80,
        notes="HR and recruiting agency listings.",
    ),

    # --- The Manifest -----------------------------------------------------
    # Verified end to end: static listing -> profile -> tracking redirect whose
    # ``u=`` parameter carries the firm's own URL -> company website. Profiles
    # answer plain HTTP with no interstitial, and ?page=N stays distinct past
    # page 120 (~30 new firms per page beyond a repeating sponsored block).
    # This is the structural equivalent of Chambers Associate for legal, which
    # is why it works where Clutch does not.
    #
    # 2026-08-24 update: themanifest.com now serves HTTP 403 on listing pages
    # AND on robots.txt - bot protection was added after the verification
    # above. The recruiting/HR entries below ship ``enabled=False``; the
    # accounting verticals are disabled the same way via sources.json
    # overrides. Re-verify before re-enabling any of them.
    SourceDefinition(
        name="The Manifest - Recruiting",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN", "DE", "PL"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/recruiting/agencies",
        priority=88,
        enabled=False,
        notes="Measured 2026-08-24: HTTP 403 on listing pages AND on robots.txt, "
              "having served ~1,600 businesses per run on 2026-08-21. Bot "
              "protection was added in between. Disabled rather than bypassed.",
    ),
    SourceDefinition(
        name="The Manifest - Accounting",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting", "finance"),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/accounting/firms",
        priority=88,
        notes="Same verified listing -> profile -> redirect -> company chain.",
    ),

    # --- The Manifest, additional verified categories --------------------
    # Each path below was checked individually and returns 30+ company
    # profiles with working ?page=N pagination. Sibling paths that turned
    # out to be landing or blog pages were left out rather than guessed at.
    SourceDefinition(
        name="The Manifest - HR Outsourcing",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/outsourcing/services",
        priority=84,
        enabled=False,
        notes="Measured 2026-08-24: HTTP 403 on listing pages AND on robots.txt, "
              "having served ~1,600 businesses per run on 2026-08-21. Bot "
              "protection was added in between. Disabled rather than bypassed.",
    ),
    SourceDefinition(
        name="The Manifest - HR Consulting",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment", "consulting",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/consulting/services",
        priority=80,
        enabled=False,
        notes="Measured 2026-08-24: HTTP 403 on listing pages AND on robots.txt, "
              "having served ~1,600 businesses per run on 2026-08-21. Bot "
              "protection was added in between. Disabled rather than bypassed.",
    ),
    SourceDefinition(
        name="The Manifest - Benefits Consulting",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("recruitment",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/hr/benefits-consulting/services",
        priority=74,
        enabled=False,
        notes="Measured 2026-08-24: HTTP 403 on listing pages AND on robots.txt, "
              "having served ~1,600 businesses per run on 2026-08-21. Bot "
              "protection was added in between. Disabled rather than bypassed.",
    ),
    SourceDefinition(
        name="The Manifest - Bookkeeping",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/accounting/bookkeeping/firms",
        priority=84,
        notes="40 profiles page 1.",
    ),
    SourceDefinition(
        name="The Manifest - Tax Preparation",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/accounting/tax-preparation/firms",
        priority=82,
        notes="42 profiles page 1.",
    ),
    SourceDefinition(
        name="The Manifest - Forensic Accounting",
        base_url="https://themanifest.com",
        source_type=SourceType.INDUSTRY_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("accounting",),
        regions=("US", "GB", "CA", "AU", "IN"),
        supports_pagination=True,
        # Verified 2026-08-21: no location-scoped URL exists for this entry
        # point, so the source cannot be aimed at a city. Geographic
        # relevance is handled downstream by candidate ranking instead.
        supports_location=False,
        category_url_template="{base}/accounting/forensic/firms",
        priority=72,
        notes="31 profiles page 1.",
    ),

    # --- known-hostile aggregators, disabled on purpose -------------------
    SourceDefinition(
        name="Yelp",
        base_url="https://www.yelp.com",
        source_type=SourceType.BUSINESS_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        enabled=False,
        access_mode=AccessMode.UNAVAILABLE,
        notes="robots.txt disallows automated access to search and biz pages.",
    ),
    SourceDefinition(
        name="Yellow Pages",
        base_url="https://www.yellowpages.com",
        source_type=SourceType.BUSINESS_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        enabled=False,
        access_mode=AccessMode.UNAVAILABLE,
        notes="robots.txt disallows automated access to search results.",
    ),
    SourceDefinition(
        name="Avvo",
        base_url="https://www.avvo.com",
        source_type=SourceType.PROFESSIONAL_DIRECTORY,
        scraper_type=ScraperType.DIRECTORY,
        categories=("legal",),
        enabled=False,
        access_mode=AccessMode.UNAVAILABLE,
        notes="Bot protection; disallowed by robots.txt.",
    ),
)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class SourceRegistry:
    """A mutable, queryable collection of :class:`SourceDefinition`.

    Lookup is by name (case-insensitive). Adding a source with an existing
    name replaces it, which is what makes the JSON file an override layer
    rather than an append-only list.
    """

    def __init__(self, sources: tuple[SourceDefinition, ...] = ()):
        self._by_name: dict[str, SourceDefinition] = {}
        for source in sources:
            self.add(source)

    # -- mutation ---------------------------------------------------------
    def add(self, source: SourceDefinition) -> SourceDefinition:
        self._by_name[source.name.strip().lower()] = source
        return source

    def remove(self, name: str) -> bool:
        return self._by_name.pop((name or "").strip().lower(), None) is not None

    def set_enabled(self, name: str, enabled: bool) -> bool:
        existing = self.get(name)
        if existing is None:
            return False
        self.add(replace(existing, enabled=enabled))
        return True

    # -- lookup -----------------------------------------------------------
    def get(self, name: str) -> SourceDefinition | None:
        return self._by_name.get((name or "").strip().lower())

    def all(self) -> list[SourceDefinition]:
        return list(self._by_name.values())

    def enabled(self) -> list[SourceDefinition]:
        return [s for s in self._by_name.values()
                if s.enabled and s.access_mode is not AccessMode.UNAVAILABLE]

    def disabled(self) -> list[SourceDefinition]:
        return [s for s in self._by_name.values()
                if not s.enabled or s.access_mode is AccessMode.UNAVAILABLE]

    def for_industry(self, industry: str) -> list[SourceDefinition]:
        """Enabled sources covering an industry. Generalists always qualify."""
        return [s for s in self.enabled() if s.matches_industry(industry)]

    def for_region(self, region: str) -> list[SourceDefinition]:
        """Enabled sources covering a region. No declared region = worldwide."""
        code = (region or "").strip().upper()
        return [s for s in self.enabled()
                if not s.regions or not code or code in {r.upper() for r in s.regions}]

    def __len__(self) -> int:
        return len(self._by_name)

    def __iter__(self):
        return iter(self._by_name.values())

    # -- serialisation ----------------------------------------------------
    def as_list(self) -> list[dict]:
        return [source_to_dict(s) for s in self._by_name.values()]


def source_to_dict(source: SourceDefinition) -> dict:
    return {
        "name": source.name,
        "base_url": source.base_url,
        "source_type": source.source_type.value,
        "scraper_type": source.scraper_type.value,
        "categories": list(source.categories),
        "regions": list(source.regions),
        "supports_search": source.supports_search,
        "supports_pagination": source.supports_pagination,
        "supports_location": source.supports_location,
        "search_url_template": source.search_url_template,
        "category_url_template": source.category_url_template,
        "access_mode": source.access_mode.value,
        "priority": source.priority,
        "enabled": source.enabled,
        "notes": source.notes,
    }


def source_from_dict(data: dict) -> SourceDefinition:
    """Build a SourceDefinition from JSON, tolerating missing optional keys."""
    name = str(data.get("name") or "").strip()
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    if not name or not base_url:
        raise ValueError("A source needs at least 'name' and 'base_url'.")
    return SourceDefinition(
        name=name,
        base_url=base_url,
        source_type=_enum(SourceType, data.get("source_type"), SourceType.BUSINESS_DIRECTORY),
        scraper_type=_enum(ScraperType, data.get("scraper_type"), ScraperType.GENERIC),
        categories=tuple(str(c).lower() for c in data.get("categories") or ()),
        regions=tuple(str(r).upper() for r in data.get("regions") or ()),
        supports_search=bool(data.get("supports_search", False)),
        supports_pagination=bool(data.get("supports_pagination", True)),
        supports_location=bool(data.get("supports_location", False)),
        search_url_template=str(data.get("search_url_template") or ""),
        category_url_template=str(data.get("category_url_template") or ""),
        access_mode=_enum(AccessMode, data.get("access_mode"), AccessMode.HTTP),
        priority=int(data.get("priority", 50)),
        enabled=bool(data.get("enabled", True)),
        notes=str(data.get("notes") or ""),
    )


def _enum(enum_cls, value, default):
    """Coerce a JSON string to an enum member, ignoring case.

    SourceType values are upper-case and the others lower-case, so we try both
    rather than encoding that difference at every call site.
    """
    if value is None:
        return default
    text = str(value).strip()
    for candidate in (text, text.upper(), text.lower()):
        try:
            return enum_cls(candidate)
        except ValueError:
            continue
    return default


#: Placeholders that make a template genuinely location-aware.
_LOCATION_PLACEHOLDERS = ("{city}", "{state}")


def validate_source(source: SourceDefinition) -> list[str]:
    """Problems with one source definition. Empty list means it is coherent.

    The check that matters: a source may not *claim* geographic support without
    a template that can actually carry a location. That contradiction is how a
    New York accounting search silently opened a global listing and crawled the
    world - measured at 8 in-area against 184 out-of-area before this existed.
    """
    problems: list[str] = []
    templates = f"{source.search_url_template} {source.category_url_template}"
    has_location = any(token in templates for token in _LOCATION_PLACEHOLDERS)

    if source.supports_location and not has_location:
        problems.append(
            "supports_location=True but no {city}/{state} placeholder in any template, "
            "so the location is silently dropped and the source returns global results"
        )
    if has_location and not source.supports_location:
        problems.append("template carries a location placeholder but supports_location=False")
    if source.supports_search and not source.search_url_template:
        problems.append("supports_search=True but search_url_template is empty")
    if "{query}" in source.search_url_template and not source.supports_search:
        problems.append("search_url_template uses {query} but supports_search=False")
    return problems


def audit_registry(registry: "SourceRegistry") -> dict[str, list[str]]:
    """Every enabled source's problems, keyed by name. Empty dict means clean."""
    found: dict[str, list[str]] = {}
    for source in registry.enabled():
        problems = validate_source(source)
        if problems:
            found[source.name] = problems
    return found


def load_registry(path: Path | str | None = None, *, include_builtin: bool = True) -> SourceRegistry:
    """Build the registry: built-ins first, then JSON overrides on top.

    A malformed or missing file is never fatal - discovery still runs on the
    built-in seed, and the problem is logged.
    """
    registry = SourceRegistry(BUILTIN_SOURCES if include_builtin else ())

    target = Path(path) if path else DEFAULT_SOURCES_FILE
    if not target.is_file():
        return registry

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read source overrides at %s: %s", target, exc)
        return registry

    entries = raw.get("sources") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        logger.warning("Source override file %s must contain a list of sources.", target)
        return registry

    added = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            registry.add(source_from_dict(entry))
            added += 1
        except (ValueError, TypeError) as exc:
            logger.warning("Skipping invalid source entry %r: %s", entry, exc)

    logger.info("Loaded %d source override(s) from %s", added, target)
    _warn_about_incoherent_sources(registry)
    return registry


def _warn_about_incoherent_sources(registry: "SourceRegistry") -> None:
    """Log every source whose capability flags contradict its templates.

    Loud rather than fatal: a mis-declared source still works, it just does not
    do what it says, and an operator needs to know which one to fix.
    """
    problems = audit_registry(registry)
    if not problems:
        return
    logger.warning(
        "%d enabled source(s) declare capabilities their templates cannot honour:",
        len(problems),
    )
    for name, issues in sorted(problems.items()):
        for issue in issues:
            logger.warning("  %s: %s", name, issue)


_default_registry: SourceRegistry | None = None


def default_registry() -> SourceRegistry:
    """The process-wide registry, loaded once from the configured file."""
    global _default_registry
    if _default_registry is None:
        from ..config import settings

        _default_registry = load_registry(settings.sources_file or None)
    return _default_registry


def reset_default_registry() -> None:
    """Force the next :func:`default_registry` call to reload. For tests."""
    global _default_registry
    _default_registry = None


__all__ = [
    "BUILTIN_SOURCES",
    "audit_registry",
    "validate_source",
    "SourceRegistry",
    "default_registry",
    "load_registry",
    "reset_default_registry",
    "source_from_dict",
    "source_to_dict",
]
