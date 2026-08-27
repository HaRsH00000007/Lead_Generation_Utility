"""Source analysis, domain discovery and multi-domain crawl orchestration."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..config import Settings
from ..constants import DomainStatus, FetchStatus, LinkType, SourceType
from ..scraper.crawler import DomainCrawlResult, crawl_domain, crawl_pagination
from ..scraper.extractor import PageExtraction, extract_page
from ..scraper.fetcher import Fetcher, FetchResult
from ..scraper.links import Candidate, build_candidates, group_by_domain, is_company_candidate
from ..scraper.parser import ParsedPage, parse
from ..scraper.source_analyzer import (
    SearchIntent,
    SourceAnalysis,
    classify_source,
    relevance_for,
)
from ..scraper.validators import registrable_domain

logger = logging.getLogger(__name__)


class SourceUnavailableError(RuntimeError):
    """The pasted page could not be read, with an honest reason."""

    def __init__(self, message: str, code: str, *, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.hint = hint


@dataclass
class SourceResult:
    url: str
    final_url: str = ""
    analysis: SourceAnalysis | None = None
    page: ParsedPage | None = None
    fetch: FetchResult | None = None
    extraction: PageExtraction | None = None
    pagination_pages: list[ParsedPage] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    raw_link_count: int = 0

    @property
    def intent(self) -> SearchIntent:
        return self.analysis.intent if self.analysis else SearchIntent()


@dataclass
class DomainTarget:
    """A company domain queued for crawling."""

    domain: str
    candidates: list[Candidate] = field(default_factory=list)
    relevance: int = 50
    relevance_reasons: list[str] = field(default_factory=list)
    anchor_text: str = ""
    discovered_from_url: str = ""
    link_relevance: int = 0

    # Provenance carried from discovery, so every lead can name the public
    # source it came from. Blank on a direct-URL run, where the user is the
    # source.
    source_type: str = ""
    source_name: str = ""
    #: Every source that listed this company. Crawled once, attributed to all.
    source_names: list[str] = field(default_factory=list)
    discovered_at: str = ""
    profile_url: str = ""
    #: Geographic assessment made from the listing/profile, before any crawl.
    geo_tier: str = "UNKNOWN"
    geo_confidence: str = "unknown"
    geo_matched_on: str = ""
    #: The page the address was actually read from.
    geo_source_url: str = ""

    @property
    def best_url(self) -> str:
        return self.candidates[0].url if self.candidates else f"https://{self.domain}/"


# ---------------------------------------------------------------------------
# Step 1: fetch and understand the source page
# ---------------------------------------------------------------------------

async def analyze_source(fetcher: Fetcher, url: str, config: Settings) -> SourceResult:
    """Fetch the pasted URL, classify it and infer intent.

    Raises SourceUnavailableError with an honest, user-facing explanation when
    the page cannot be read. We never pretend a blocked page succeeded.
    """
    result = SourceResult(url=url)
    # The source page is user-supplied and fetched once; robots still applies.
    fetch = await fetcher.fetch(url)
    result.fetch = fetch
    result.final_url = fetch.final_url or url

    if not fetch.ok:
        raise _source_error(url, fetch)

    page = parse(fetch.html, fetch.final_url)
    result.page = page
    result.analysis = classify_source(fetch.final_url, page)
    result.extraction = extract_page(page, fetch.final_url)

    raw_links = page.links()
    result.raw_link_count = len(raw_links)

    intent_keywords = result.analysis.intent.keyword_tuple()
    candidates = build_candidates(
        raw_links,
        fetch.final_url,
        intent_keywords=intent_keywords,
        include_same_domain=True,
        include_external=True,
    )

    # A search-results page that yielded no external links means the engine
    # served us a shell or an interstitial. Say so plainly.
    if result.analysis.source_type is SourceType.SEARCH_RESULTS:
        external = [c for c in candidates if c.is_external and is_company_candidate(c.url)]
        if not external:
            raise SourceUnavailableError(
                "The search engine did not expose any result links to the scraper. "
                "Search engines commonly serve a JavaScript or verification page to "
                "non-browser clients, and this tool does not attempt to bypass that.",
                code="SEARCH_RESULTS_NOT_EXPOSED",
                hint=(
                    "Paste a directory, association or listing page instead - for example "
                    "a bar association member directory, a Yelp/Yellow Pages category page, "
                    "or an industry association's 'find a professional' page."
                ),
            )

    result.candidates = candidates

    # Directory pagination is often the single biggest multiplier on lead count.
    if config.crawl_source_pagination and result.analysis.source_type in (
        SourceType.DIRECTORY,
        SourceType.COMPANY_LISTING,
        SourceType.PROFESSIONAL_LISTING,
        SourceType.SEARCH_RESULTS,
    ):
        extra = await crawl_pagination(
            fetcher,
            page,
            fetch.final_url,
            max_pages=config.max_source_pagination_pages,
            intent_keywords=intent_keywords,
        )
        for page_fetch in extra:
            if not page_fetch.ok:
                continue
            extra_page = parse(page_fetch.html, page_fetch.final_url)
            result.pagination_pages.append(extra_page)
            extra_links = extra_page.links()
            result.raw_link_count += len(extra_links)
            result.candidates.extend(
                build_candidates(
                    extra_links,
                    page_fetch.final_url,
                    intent_keywords=intent_keywords,
                    include_same_domain=True,
                    include_external=True,
                )
            )

    return result


def _source_error(url: str, fetch: FetchResult) -> SourceUnavailableError:
    status = fetch.status
    generic_hint = (
        "Try a different public page - a business directory, association member list, "
        "or company listing page usually works well."
    )
    mapping = {
        FetchStatus.BLOCKED: (
            "The page returned an anti-bot or verification interstitial instead of content. "
            "This tool does not bypass CAPTCHAs or bot protection.",
            generic_hint,
        ),
        FetchStatus.JS_REQUIRED: (
            "The page requires JavaScript to render its content, so no public data was "
            "available in the HTML response.",
            generic_hint,
        ),
        FetchStatus.ROBOTS_BLOCKED: (
            "This site's robots.txt disallows automated access to that URL, and we respect it.",
            generic_hint,
        ),
        FetchStatus.HTTP_403: ("The site refused the request (HTTP 403).", generic_hint),
        FetchStatus.HTTP_404: ("That page was not found (HTTP 404).", "Check the URL and try again."),
        FetchStatus.HTTP_429: (
            "The site is rate-limiting requests (HTTP 429). Wait a few minutes and retry.",
            "",
        ),
        FetchStatus.HTTP_5XX: ("The site returned a server error.", "Try again later."),
        FetchStatus.TIMEOUT: ("The site did not respond in time.", "Try again or use a different source."),
        FetchStatus.DNS_ERROR: ("That domain could not be resolved.", "Check the URL for typos."),
        FetchStatus.TLS_ERROR: ("The site's TLS certificate could not be verified.", ""),
        FetchStatus.SSRF_BLOCKED: (
            "That URL points at a private or internal address and was refused.",
            "Only public http:// and https:// pages can be processed.",
        ),
        FetchStatus.NON_HTML: ("That URL is not an HTML page.", "Paste a normal web page URL."),
        FetchStatus.CONTENT_TOO_LARGE: ("The page is too large to process safely.", ""),
    }
    message, hint = mapping.get(
        status, (f"The page could not be fetched ({status.value}).", generic_hint)
    )
    if fetch.error and status not in (FetchStatus.BLOCKED, FetchStatus.JS_REQUIRED):
        message = f"{message}"
    return SourceUnavailableError(message, code=status.value, hint=hint)


# ---------------------------------------------------------------------------
# Step 2: turn candidate links into company domains worth crawling
# ---------------------------------------------------------------------------

# When the pasted page belongs to one organisation rather than listing many,
# that organisation's own site is the most valuable thing to crawl.
SINGLE_ORG_SOURCE_TYPES = {
    SourceType.COMPANY_WEBSITE,
    SourceType.COMPANY_LISTING,
    SourceType.PROFESSIONAL_LISTING,
    SourceType.UNKNOWN,
}


def resolve_domains(
    source: SourceResult,
    config: Settings,
    *,
    max_domains: int | None = None,
) -> tuple[list[DomainTarget], dict[str, int]]:
    """Group candidates into domains, score relevance, apply the budget.

    Returns (targets, funnel counters).
    """
    source_domain = registrable_domain(source.final_url or source.url)
    intent = source.intent

    candidates = source.candidates[: config.max_source_links * 3]
    unique_urls = {c.url for c in candidates}

    # Keep only plausible company domains, excluding the source site itself.
    company_candidates = [
        c
        for c in candidates
        if c.is_external
        and is_company_candidate(c.url)
        and c.domain != source_domain
        and c.link_type not in (LinkType.SOCIAL, LinkType.IRRELEVANT)
    ]

    grouped = group_by_domain(company_candidates)
    all_domains = {c.domain for c in candidates if c.domain}

    targets: list[DomainTarget] = []
    for domain, domain_candidates in grouped.items():
        best = domain_candidates[0]
        # Relevance from what the source page said about this company: its
        # anchor text and the surrounding listing text.
        text = " ".join(c.context for c in domain_candidates[:4])
        anchor = " ".join(c.anchor_text for c in domain_candidates[:4])
        relevance, reasons = relevance_for(
            intent,
            company_name=best.anchor_text,
            domain=domain,
            text=text,
            anchor=anchor,
        )
        # A strong link score is itself evidence of usefulness.
        combined = int(0.7 * relevance + 0.3 * best.relevance)
        targets.append(
            DomainTarget(
                domain=domain,
                candidates=domain_candidates[:8],
                relevance=combined,
                relevance_reasons=reasons,
                anchor_text=best.anchor_text,
                discovered_from_url=best.source_url,
                link_relevance=best.relevance,
            )
        )

    targets.sort(key=lambda t: (-t.relevance, -t.link_relevance, t.domain))
    relevant = [t for t in targets if t.relevance >= config.min_domain_relevance]

    limit = max_domains if max_domains is not None else config.max_domains_per_run
    queued = relevant[:limit]

    # Crawl the source's own site when the page represents a single company.
    # Without this, pasting a firm's website returns leads from every site it
    # links to except the firm itself.
    source_type = source.analysis.source_type if source.analysis else SourceType.UNKNOWN
    if source_domain and source_type in SINGLE_ORG_SOURCE_TYPES:
        internal = [
            c for c in candidates
            if c.domain == source_domain and c.link_type not in (LinkType.IRRELEVANT, LinkType.SOCIAL)
        ][:12]
        queued.insert(
            0,
            DomainTarget(
                domain=source_domain,
                candidates=internal,
                relevance=100,
                relevance_reasons=["source_page_company"],
                anchor_text=source.extraction.company_name if source.extraction else "",
                discovered_from_url=source.final_url,
                link_relevance=100,
            ),
        )

    funnel = {
        "raw_links_found": source.raw_link_count,
        "unique_urls": len(unique_urls),
        "unique_domains": len(all_domains),
        "relevant_domains": len(relevant),
        "domains_queued": len(queued),
        "domains_discarded_irrelevant": len(targets) - len(relevant),
        "domains_over_budget": max(0, len(relevant) - len(queued)),
    }
    return queued, funnel


# ---------------------------------------------------------------------------
# Step 2b: businesses reachable only through the directory's own profile pages
# ---------------------------------------------------------------------------

# Source types whose pages list many businesses, and are therefore worth
# opening profile pages from. A single company's own website is not.
PROFILE_BEARING_SOURCE_TYPES = {
    SourceType.DIRECTORY,
    SourceType.COMPANY_LISTING,
    SourceType.PROFESSIONAL_LISTING,
    SourceType.SEARCH_RESULTS,
}


def _structured(intent: SearchIntent) -> "StructuredIntent":
    """Adapt the page analyser's SearchIntent to the discovery StructuredIntent.

    The scrapers were written against the richer type; the source analyser
    predates it and produces the narrower one.
    """
    from ..discovery.models import StructuredIntent

    return StructuredIntent(
        raw_query=intent.raw_query,
        industry=intent.industry,
        business_type=intent.business_type,
        location=intent.location,
        city=intent.city,
        state=intent.state,
        keywords=list(intent.keywords),
        confidence=intent.confidence,
    )


def profile_candidates(source: SourceResult, config: Settings) -> list["BusinessCandidate"]:
    """Businesses on the pasted page that are linked only by a profile URL.

    A directory listing frequently links each business to its own page on the
    directory rather than to the company's website - so link-based discovery
    sees almost no external domains. These candidates carry a ``profile_url``
    and no domain; resolving them is a separate, budgeted step.

    Returns [] for a page that is not a listing, so a direct-URL run against a
    single company's website behaves exactly as it did before.
    """
    from ..discovery.models import BusinessCandidate  # noqa: F401  (typing only)
    from ..scrapers.directory import DirectoryScraper

    if source.page is None or source.analysis is None:
        return []
    if source.analysis.source_type not in PROFILE_BEARING_SOURCE_TYPES:
        return []

    # Parsing only - no fetching happens here, so the scraper needs no Fetcher.
    scraper = DirectoryScraper(None, config=config, intent=_structured(source.intent))
    found: list[BusinessCandidate] = []
    seen: set[str] = set()

    for page in [source.page, *source.pagination_pages]:
        page_url = page.url or source.final_url
        try:
            businesses = scraper.parse_listing(page, page_url)
        except Exception:  # a malformed listing must not abort the run
            logger.warning("profile_candidates: parse failed for %s", page_url, exc_info=True)
            continue
        for business in businesses:
            if business.domain or not business.profile_url:
                continue          # already crawlable, or nothing to resolve
            key = business.profile_url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            business.source_url = business.source_url or source.final_url
            business.source_name = business.source_name or registrable_domain(source.final_url)
            found.append(business)

    found.sort(key=lambda b: -b.relevance)
    return found


def targets_from_businesses(
    businesses: list["BusinessCandidate"],
    config: Settings,
    *,
    exclude_domains: set[str] | None = None,
    limit: int | None = None,
) -> list[DomainTarget]:
    """Turn resolved business candidates into crawl targets."""
    from ..scraper.links import Candidate

    exclude = exclude_domains or set()
    limit = limit if limit is not None else config.max_domains_per_run
    targets: list[DomainTarget] = []
    seen: set[str] = set()

    for business in businesses:
        domain = business.domain
        if not domain or domain in seen or domain in exclude:
            continue
        if business.relevance < config.min_domain_relevance:
            continue
        seen.add(domain)
        seeds = [business.website_url] if business.website_url else []
        targets.append(
            DomainTarget(
                domain=domain,
                candidates=[
                    Candidate(url=url, domain=domain, host=domain,
                              anchor_text=business.company_name,
                              relevance=business.relevance,
                              source_url=business.source_url, is_external=True)
                    for url in seeds
                ],
                relevance=business.relevance,
                relevance_reasons=list(business.relevance_reasons),
                anchor_text=business.company_name,
                discovered_from_url=business.profile_url or business.source_url,
                link_relevance=business.relevance,
                source_type=business.source_type.value,
                source_name=business.source_name,
                source_names=list(business.source_names) or (
                    [business.source_name] if business.source_name else []
                ),
                discovered_at=business.discovered_at,
                profile_url=business.profile_url,
            )
        )
        if len(targets) >= limit:
            break
    return targets


# ---------------------------------------------------------------------------
# Step 3: crawl every queued domain with bounded concurrency
# ---------------------------------------------------------------------------

@dataclass
class CrawlProgress:
    domains_total: int = 0
    domains_done: int = 0
    domains_crawled: int = 0
    domains_failed: int = 0
    domains_blocked: int = 0
    pages_crawled: int = 0
    pages_failed: int = 0
    emails_found: int = 0
    failures: dict[str, int] = field(default_factory=dict)

    def absorb(self, result: DomainCrawlResult) -> None:
        self.domains_done += 1
        self.pages_crawled += result.pages_fetched
        self.pages_failed += result.pages_failed
        self.emails_found += result.emails_found
        if result.status is DomainStatus.BLOCKED:
            self.domains_blocked += 1
        elif result.status is DomainStatus.FAILED:
            self.domains_failed += 1
        else:
            self.domains_crawled += 1
        for key, count in result.failures.items():
            self.failures[key] = self.failures.get(key, 0) + count


async def crawl_domains(
    fetcher: Fetcher,
    targets: list[DomainTarget],
    config: Settings,
    *,
    intent: SearchIntent | None = None,
    max_pages_per_domain: int | None = None,
    total_page_budget: int | None = None,
    on_domain_done=None,
    should_stop=None,
    progress: CrawlProgress | None = None,
) -> list[DomainCrawlResult]:
    """Crawl every target domain concurrently, respecting the global budget."""
    progress = progress or CrawlProgress()
    progress.domains_total = len(targets)
    budget_remaining = total_page_budget if total_page_budget is not None else config.max_total_pages
    budget_lock = asyncio.Lock()
    per_domain_cap = (
        max_pages_per_domain if max_pages_per_domain is not None else config.max_pages_per_domain
    )

    # Domain-level concurrency; the fetcher still bounds actual requests.
    domain_slots = asyncio.Semaphore(max(1, config.max_parallel_domains))
    results: list[DomainCrawlResult] = []

    async def run(target: DomainTarget) -> DomainCrawlResult:
        nonlocal budget_remaining
        async with domain_slots:
            if should_stop is not None and should_stop():
                return DomainCrawlResult(domain=target.domain, status=DomainStatus.SKIPPED_BUDGET)
            # The budget is a reservation, not a check-then-decrement: each
            # domain atomically takes its page allowance up front and returns
            # what it did not use. Concurrent domains reading one shared
            # counter could otherwise overshoot max_total_pages by a domain's
            # worth per parallel slot.
            async with budget_lock:
                reserved = max(0, min(per_domain_cap, budget_remaining))
                budget_remaining -= reserved
            if reserved <= 0:
                return DomainCrawlResult(
                    domain=target.domain,
                    status=DomainStatus.SKIPPED_BUDGET,
                    error="Global page budget exhausted.",
                )
            try:
                result = await crawl_domain(
                    fetcher,
                    target.domain,
                    target.candidates,
                    config=config,
                    intent=intent,
                    max_pages=reserved,
                    should_stop=should_stop,
                    discovered_from=target.discovered_from_url,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad domain must never kill the run
                logger.exception("Domain crawl failed for %s", target.domain)
                result = DomainCrawlResult(
                    domain=target.domain,
                    status=DomainStatus.FAILED,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )

            used = result.pages_fetched + result.pages_failed
            async with budget_lock:
                budget_remaining += max(0, reserved - used)

            # Carry the source-page relevance forward when the crawl itself
            # could not judge (e.g. nothing fetched).
            if not result.relevance_reasons:
                result.relevance = target.relevance
                result.relevance_reasons = target.relevance_reasons
            else:
                result.relevance = max(result.relevance, target.relevance)

            progress.absorb(result)
            if on_domain_done is not None:
                outcome = on_domain_done(target, result, progress)
                if asyncio.iscoroutine(outcome):
                    await outcome
            return result

    gathered = await asyncio.gather(*(run(t) for t in targets), return_exceptions=True)
    for item in gathered:
        if isinstance(item, DomainCrawlResult):
            results.append(item)
        elif isinstance(item, BaseException) and not isinstance(item, asyncio.CancelledError):
            logger.warning("Domain task raised: %s", item)
    return results
