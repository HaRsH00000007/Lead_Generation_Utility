"""The cheap geo-discovery pass, run before the expensive deep crawl.

Why this exists
---------------
Measured on an accounting run over New York: 737 companies discovered, 97 deep
crawled, 203 leads, **5 in area** - 2.5%. Ranking candidates by geography could
not help, because none of them had a geography *yet*: The Manifest publishes no
company address on its listings, and its profile pages carry only The Manifest's
own Washington DC office. Every candidate reached the ranking stage as UNKNOWN,
so sorting them changed nothing.

Geography was therefore only discovered *after* paying for a full deep crawl -
five pages per company, browser escalation included - by which point the budget
was already spent on companies that could never qualify.

This module gets the answer first, cheaply:

    homepage -> /contact -> /about -> ...      (HTTP, stop at the first address)
        -> structured address parse
        -> geographic verdict
        -> only then decide whether the deep crawl is worth it

It is HTTP-first on purpose. A page is escalated to the browser only when the
server-rendered HTML has no usable content, and those escalations are charged to
their own :class:`BrowserLane`, so a wide probe can never consume the deep
crawl's browser allowance.

What it will not do
-------------------
* Use the directory's own address as the company's - the bug that made every
  Manifest company look like it was in Washington DC.
* Infer a location from the email domain, the company name, or the query. A
  company with no published address stays UNKNOWN.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..config import Settings, settings as default_settings
from ..crawler.config import BrowserLane, CrawlConfig, crawl_config as default_crawl_config
from ..scraper.extractor import extract_page
from ..scraper.fetcher import Fetcher, browser_lane
from ..scraper.parser import parse
from .address import merge_address
from .geography import GeoConfidence, GeoTier, GeoVerdict, classify_geography
from .models import BusinessCandidate, StructuredIntent

logger = logging.getLogger(__name__)

#: Pages tried per company, in order. The homepage answers most of the time;
#: a contact page answers most of the rest.
PROBE_PATHS: tuple[str, ...] = ("/", "/contact", "/about", "/contact-us", "/about-us")


@dataclass(slots=True)
class GeoProbeResult:
    """What the probe learned about one company."""

    domain: str = ""
    verdict: GeoVerdict = field(default_factory=GeoVerdict)
    #: The page the address was actually read from.
    source_url: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    postal_code: str = ""
    address: str = ""
    pages_fetched: int = 0
    browser_pages: int = 0
    attempted: bool = False
    error: str = ""

    @property
    def found_location(self) -> bool:
        return self.verdict.tier is not GeoTier.UNKNOWN

    def as_dict(self) -> dict:
        return {
            "domain": self.domain,
            "geo_tier": self.verdict.tier.value,
            "geo_confidence": self.verdict.confidence.value,
            "geo_matched_on": self.verdict.matched_on,
            "geo_source_url": self.source_url,
            "pages_fetched": self.pages_fetched,
            "browser_pages": self.browser_pages,
        }


@dataclass
class GeoProbeStats:
    """Run-level counters, surfaced in the discovery report."""

    companies_discovered: int = 0
    geo_probe_attempted: int = 0
    geo_probe_http: int = 0
    geo_probe_browser: int = 0
    geo_probe_pages: int = 0
    geo_probe_failed: int = 0
    tiers: dict[str, int] = field(default_factory=lambda: {t.value: 0 for t in GeoTier})
    deep_crawl_eligible: int = 0
    deep_crawl_skipped_out_of_area: int = 0
    deep_crawl_skipped_by_policy: int = 0

    def record(self, result: GeoProbeResult, *, eligible: bool) -> None:
        self.geo_probe_attempted += 1
        self.geo_probe_pages += result.pages_fetched
        if result.browser_pages:
            self.geo_probe_browser += 1
        else:
            self.geo_probe_http += 1
        if result.error:
            self.geo_probe_failed += 1
        self.tiers[result.verdict.tier.value] += 1
        if eligible:
            self.deep_crawl_eligible += 1
        elif result.verdict.tier is GeoTier.OUT_OF_AREA:
            self.deep_crawl_skipped_out_of_area += 1
        else:
            self.deep_crawl_skipped_by_policy += 1

    def as_dict(self) -> dict:
        return {
            "companies_discovered": self.companies_discovered,
            "geo_probe_attempted": self.geo_probe_attempted,
            "geo_probe_http": self.geo_probe_http,
            "geo_probe_browser": self.geo_probe_browser,
            "geo_probe_pages": self.geo_probe_pages,
            "geo_probe_failed": self.geo_probe_failed,
            "exact_city": self.tiers[GeoTier.EXACT_CITY.value],
            "metro_area": self.tiers[GeoTier.METRO_AREA.value],
            "state": self.tiers[GeoTier.STATE.value],
            "country": self.tiers[GeoTier.COUNTRY.value],
            "unknown": self.tiers[GeoTier.UNKNOWN.value],
            "out_of_area": self.tiers[GeoTier.OUT_OF_AREA.value],
            "deep_crawl_eligible": self.deep_crawl_eligible,
            "deep_crawl_skipped_out_of_area": self.deep_crawl_skipped_out_of_area,
            "deep_crawl_skipped_by_policy": self.deep_crawl_skipped_by_policy,
        }


def deep_crawl_allowed(tier: GeoTier, config: CrawlConfig) -> bool:
    """Does this verdict justify the expensive crawl?

    Proven in-area tiers always do. The ambiguous ones are a policy decision,
    not a technical one, so they are configurable - and UNKNOWN defaults to
    *yes*, because a company that publishes no address may still be local and
    dropping it would be guessing.
    """
    if tier.is_qualified:                      # EXACT_CITY / METRO_AREA / STATE
        return True
    if tier is GeoTier.COUNTRY:
        return config.geo_deep_crawl_country
    if tier is GeoTier.UNKNOWN:
        return config.geo_deep_crawl_unknown
    return config.geo_deep_crawl_out_of_area   # OUT_OF_AREA


class GeoProbe:
    """Read a company's own location off its own site, cheaply."""

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        config: Settings | None = None,
        crawl_config: CrawlConfig | None = None,
        intent: StructuredIntent | None = None,
    ):
        self.fetcher = fetcher
        self.settings = config or default_settings
        self.crawl_config = crawl_config or default_crawl_config
        self.intent = intent or StructuredIntent()

    # -- one company -------------------------------------------------------
    async def probe(self, domain: str, website_url: str = "",
                    should_stop=None) -> GeoProbeResult:
        """Try a few cheap pages until one publishes an address.

        Never raises: an unreachable company comes back UNKNOWN with the
        reason recorded, and remains eligible for the deep crawl under policy.
        """
        result = GeoProbeResult(domain=domain, attempted=True)
        if not domain:
            result.error = "no domain"
            return result

        scheme, host = _split(website_url, domain)
        before_browser = self.fetcher.browser_pages

        for path in PROBE_PATHS[: self.crawl_config.geo_probe_max_pages]:
            # Checked between every page, not just between companies: a slow
            # site must not hold a cancelled run hostage for its whole probe.
            if should_stop is not None and should_stop():
                result.error = result.error or "cancelled"
                break
            url = f"{scheme}://{host}{path}" if path != "/" else f"{scheme}://{host}/"
            # Charged to the geo lane, so escalations here cannot spend the
            # deep crawl's browser budget.
            with browser_lane(BrowserLane.GEO):
                fetch = await self.fetcher.fetch(url)
            result.pages_fetched += 1

            if not fetch.ok:
                result.error = result.error or fetch.status.value
                # A homepage that is blocked or missing usually means the rest
                # will be too; a missing /contact is unremarkable.
                # A homepage that refuses us usually means the whole site does:
                # bot protection is applied site-wide, not per path. Giving up
                # after one fetch keeps the probe cheap - continuing would cost
                # three fetches per company across hundreds of them. The trade
                # is that we miss the rare site whose homepage alone is
                # protected; those stay UNKNOWN and remain deep-crawl eligible.
                if path == "/" and fetch.status.value in (
                    "ROBOTS_BLOCKED", "BLOCKED", "HTTP_403", "HTTP_429",
                    "DNS_ERROR", "SSRF_BLOCKED", "TLS_ERROR",
                ):
                    break
                continue

            found = self._read_location(fetch.html, fetch.final_url)
            if found is not None:
                city, state, country, postal, address = found
                result.city, result.state = city, state
                result.country, result.postal_code = country, postal
                result.address = address
                result.source_url = fetch.final_url
                result.error = ""
                break

        result.browser_pages = self.fetcher.browser_pages - before_browser
        result.verdict = self._classify(result)
        return result

    def _read_location(self, html: str, url: str):
        """(city, state, country, postal, address) from one page, or None.

        Uses the existing extractor, so JSON-LD, microdata, footer text and
        visible address blocks are all covered by code already under test.
        """
        try:
            extraction = extract_page(parse(html, url), url)
        except Exception as exc:
            logger.debug("geo probe extraction failed for %s: %s", url, exc)
            return None

        parsed = merge_address(
            city=extraction.city,
            state=extraction.state,
            country=extraction.country,
            postal_code=extraction.postal_code,
            address=extraction.address,
        )
        if not parsed.has_place:
            return None
        return (parsed.city, parsed.state, parsed.country, parsed.postal_code,
                extraction.address or parsed.raw)

    def _classify(self, result: GeoProbeResult) -> GeoVerdict:
        """Place the probed company. Its own site is the strongest evidence."""
        if not (result.city or result.state or result.country or result.address):
            return GeoVerdict(GeoTier.UNKNOWN, GeoConfidence.UNKNOWN, "",
                              [result.error or "no_published_location"])
        return classify_geography(
            company_city=result.city,
            company_state=result.state,
            company_country=result.country,
            company_address=result.address,
            company_postal_code=result.postal_code,
            search_city=self.intent.city,
            search_state=self.intent.state,
            search_country=self.intent.country,
            confidence=GeoConfidence.COMPANY_WEBSITE,
        )

    # -- many companies ----------------------------------------------------
    async def probe_many(
        self,
        candidates: list[BusinessCandidate],
        *,
        limit: int | None = None,
        should_stop=None,
        on_result=None,
    ) -> dict[str, GeoProbeResult]:
        """Probe every crawlable candidate, bounded and concurrently.

        Returns {domain: result}. Candidates without a resolved domain are
        skipped - there is nothing to probe until profile resolution has given
        them a website.
        """
        pending: list[BusinessCandidate] = []
        seen: set[str] = set()
        for candidate in candidates:
            if not candidate.domain or candidate.domain in seen:
                continue
            seen.add(candidate.domain)
            pending.append(candidate)

        budget = limit if limit is not None else self.crawl_config.geo_probe_max_companies
        pending = pending[: max(0, budget)]
        if not pending:
            return {}

        # Probes are cheap HTTP fetches, so they parallelise like the deep
        # crawl's domains do - not like its per-page requests.
        slots = asyncio.Semaphore(max(1, min(self.settings.max_parallel_domains, 16)))
        results: dict[str, GeoProbeResult] = {}
        lock = asyncio.Lock()

        async def run(candidate: BusinessCandidate) -> None:
            async with slots:
                if should_stop is not None and should_stop():
                    return
                try:
                    # One wedged company (a hung fetch, a tarpit) must not
                    # stall the whole stage; past the wall it goes UNKNOWN
                    # and stays deep-crawl eligible under policy.
                    outcome = await asyncio.wait_for(
                        self.probe(candidate.domain, candidate.website_url,
                                   should_stop=should_stop),
                        self.settings.geo_probe_company_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    logger.warning("geo probe timed out for %s after %.0fs",
                                   candidate.domain,
                                   self.settings.geo_probe_company_timeout)
                    outcome = GeoProbeResult(domain=candidate.domain, attempted=True,
                                             error="probe_timeout")
                    outcome.verdict = GeoVerdict(GeoTier.UNKNOWN, GeoConfidence.UNKNOWN,
                                                 "", ["probe_timeout"])
                except Exception as exc:
                    logger.warning("geo probe failed for %s: %s", candidate.domain, exc)
                    outcome = GeoProbeResult(domain=candidate.domain, attempted=True,
                                             error=f"{type(exc).__name__}")
                    outcome.verdict = GeoVerdict(GeoTier.UNKNOWN, GeoConfidence.UNKNOWN,
                                                 "", ["probe_error"])
                async with lock:
                    results[candidate.domain] = outcome
                if on_result is not None:
                    emitted = on_result(candidate, outcome)
                    if asyncio.iscoroutine(emitted):
                        await emitted

        await asyncio.gather(*(run(c) for c in pending), return_exceptions=True)
        return results


def _split(website_url: str, domain: str) -> tuple[str, str]:
    """(scheme, host) preferring the resolved website's own scheme and host."""
    from urllib.parse import urlsplit

    if website_url:
        parts = urlsplit(website_url)
        if parts.scheme in ("http", "https") and parts.netloc:
            return parts.scheme, parts.netloc
    return "https", domain


def apply_probe(candidate: BusinessCandidate, result: GeoProbeResult) -> None:
    """Write the probe's findings onto the candidate, without inventing anything.

    Only fills a field the listing left empty, except for the geographic
    verdict itself - the company's own site outranks a directory there.
    """
    for name, value in (("city", result.city), ("state", result.state),
                        ("country", result.country), ("postal_code", result.postal_code),
                        ("address", result.address)):
        if value and not getattr(candidate, name, ""):
            setattr(candidate, name, value)
    if result.found_location:
        reason = f"geo:{result.verdict.tier.value.lower()}"
        if reason not in candidate.relevance_reasons:
            candidate.relevance_reasons.append(reason)


__all__ = [
    "PROBE_PATHS",
    "GeoProbe",
    "GeoProbeResult",
    "GeoProbeStats",
    "apply_probe",
    "deep_crawl_allowed",
]
