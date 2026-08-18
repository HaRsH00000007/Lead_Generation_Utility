"""Per-domain crawling driven by a priority queue.

For each company domain we crawl a small, high-value set of pages: the ones a
human would open to find who works there and how to reach them. Contact/team/
profile pages outrank everything else, discovered internal links feed back into
the queue, and the whole thing is bounded by ``max_pages_per_domain``.

The crawler never leaves the target domain (subdomains of the same registrable
domain are allowed - many firms put their team on people.example.com).
"""

from __future__ import annotations

import asyncio
import heapq
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from ..config import Settings, settings as default_settings
from ..constants import DomainStatus, FetchStatus, LinkType
from .extractor import PageExtraction, extract_page
from .fetcher import Fetcher, FetchResult
from .links import (
    Candidate,
    build_candidates,
    classify_link,
    domain_of,
    guess_priority_paths,
    is_fetchable,
    normalize_url,
)
from .parser import parse
from .source_analyzer import SearchIntent, relevance_for
from .validators import registrable_domain

logger = logging.getLogger(__name__)

PageHook = Callable[[str, PageExtraction], Awaitable[None] | None]


@dataclass(order=True)
class _QueueItem:
    sort_key: tuple
    url: str = field(compare=False)
    depth: int = field(default=0, compare=False)
    link_type: LinkType = field(default=LinkType.UNKNOWN, compare=False)
    discovered_from: str = field(default="", compare=False)
    #: True when nothing linked to this URL - it is a guessed path like
    #: /our-team that may simply not exist.
    speculative: bool = field(default=False, compare=False)


@dataclass
class DomainCrawlResult:
    domain: str
    status: DomainStatus = DomainStatus.CRAWLED
    pages_fetched: int = 0
    pages_failed: int = 0
    extractions: list[PageExtraction] = field(default_factory=list)
    failures: dict[str, int] = field(default_factory=dict)
    company_name: str = ""
    relevance: int = 50
    relevance_reasons: list[str] = field(default_factory=list)
    crawled_urls: list[str] = field(default_factory=list)
    blocked: bool = False
    js_required: bool = False
    error: str = ""

    @property
    def emails_found(self) -> int:
        return sum(len(e.emails) for e in self.extractions)


class PriorityCrawlQueue:
    """Max-heap over link priority with de-duplication."""

    def __init__(self) -> None:
        self._heap: list[_QueueItem] = []
        self._seen: set[str] = set()
        self._counter = 0

    def push(self, url: str, priority: int, *, depth: int = 0, link_type: LinkType = LinkType.UNKNOWN, discovered_from: str = "", speculative: bool = False) -> bool:
        key = url.rstrip("/").lower()
        if key in self._seen:
            return False
        self._seen.add(key)
        self._counter += 1
        # Negative priority => highest first. Counter keeps it stable/FIFO.
        heapq.heappush(
            self._heap,
            _QueueItem(
                sort_key=(-priority, depth, self._counter),
                url=url,
                depth=depth,
                link_type=link_type,
                discovered_from=discovered_from,
                speculative=speculative,
            ),
        )
        return True

    def pop(self) -> _QueueItem | None:
        if not self._heap:
            return None
        return heapq.heappop(self._heap)

    def requeue(self, item: _QueueItem) -> None:
        """Put a popped item back, keeping its original priority.

        Distinct from :meth:`push`, which de-duplicates against everything ever
        queued - a popped URL is already in ``_seen``, so pushing it again
        would silently drop it.
        """
        heapq.heappush(self._heap, item)

    def __len__(self) -> int:
        return len(self._heap)

    @property
    def seen_count(self) -> int:
        return len(self._seen)


def seed_queue_for_domain(
    domain: str,
    known_urls: list[Candidate] | list[str],
    *,
    scheme: str = "https",
    include_guessed_paths: bool = True,
) -> PriorityCrawlQueue:
    """Build the initial queue for a company domain.

    Seeds are: the homepage, every URL we already saw pointing at this domain
    (ranked by their link score), and well-known contact/team paths.
    """
    queue = PriorityCrawlQueue()
    root = f"{scheme}://{domain}/"
    queue.push(root, 90, depth=0, link_type=LinkType.COMPANY_WEBSITE)

    for entry in known_urls:
        if isinstance(entry, Candidate):
            url, priority, kind = entry.url, max(40, entry.relevance), entry.link_type
        else:
            url, priority, kind = entry, 60, LinkType.UNKNOWN
        if url and is_fetchable(url):
            queue.push(url, priority, depth=0, link_type=kind)

    if include_guessed_paths:
        for path, priority in guess_priority_paths():
            url = f"{scheme}://{domain}{path}"
            # Classify the guess so its children inherit the right treatment:
            # a person page found under a seeded /team must be recognisable as
            # coming from a people listing.
            queue.push(url, priority - 10, depth=1,
                       link_type=classify_link(url, path.strip("/"), same_domain=True),
                       speculative=True)

    return queue


async def crawl_domain(
    fetcher: Fetcher,
    domain: str,
    seeds: list[Candidate] | list[str],
    *,
    config: Settings | None = None,
    intent: SearchIntent | None = None,
    max_pages: int | None = None,
    budget: Callable[[], int] | None = None,
    on_page: PageHook | None = None,
    should_stop: Callable[[], bool] | None = None,
    discovered_from: str = "",
    batch_size: int | None = None,
) -> DomainCrawlResult:
    """Crawl one company domain and extract contacts from every page.

    ``budget`` returns the number of page fetches still available globally;
    the crawl stops early when it hits zero. ``should_stop`` lets a cancelled
    job abort mid-domain.

    ``batch_size`` controls how many queued URLs are taken per round. 1 is the
    original strictly-sequential crawl. Larger values fetch a round together,
    which lets the fetcher group any browser rendering into a single dispatched
    pass - the win is on domains that need a browser, where N pages would
    otherwise mean N browser round-trips. Results are still processed in the
    priority order they were popped, and links discovered in one round are
    queued before the next round is chosen. Defaults to the configured
    ``CRAWLER_BATCH_SIZE``.
    """
    config = config or default_settings
    intent = intent or SearchIntent()
    limit = max_pages if max_pages is not None else config.max_pages_per_domain
    crawl_config = getattr(fetcher, "crawl_config", None)
    if batch_size is None:
        batch_size = getattr(crawl_config, "batch_size", 1) if crawl_config else 1
    batch_size = max(1, int(batch_size))
    # Round size to switch to once this domain has shown it needs rendering.
    browser_batch = max(
        batch_size,
        getattr(crawl_config, "browser_batch_size", batch_size) if crawl_config else batch_size,
    )
    result = DomainCrawlResult(domain=domain)

    queue = seed_queue_for_domain(domain, seeds)
    intent_keywords = intent.keyword_tuple()
    fetched = 0
    consecutive_failures = 0
    stop_crawl = False

    while fetched < limit and not stop_crawl:
        if should_stop is not None and should_stop():
            result.status = DomainStatus.CRAWLED
            break

        # --- take one round off the queue ---------------------------------
        # The queue is only re-read between rounds, so a batch is chosen before
        # any of its pages has been parsed. With batch_size=1 this is exactly
        # the original page-at-a-time crawl.
        room = limit - fetched
        if budget is not None:
            remaining = budget()
            if remaining <= 0:
                result.status = DomainStatus.SKIPPED_BUDGET
                break
            room = min(room, remaining)
        # Batch only once the domain has proved it needs a browser: there the
        # cost is a round-trip per page and grouping removes it. On the HTTP
        # path a bigger round just spends the budget on speculative 404s.
        room = min(room, browser_batch if result.js_required else batch_size)

        # Fill the round, but take at most one *speculative* URL from it.
        #
        # This is the measured failure mode of naive batching: the queue is
        # seeded with guessed paths (/contact, /contactus, /our-team, ...) and
        # most of them 404. Popped one at a time, the first real page's own
        # links outrank the remaining guesses so they are never fetched; popped
        # five at a time, the round is mostly 404s and the page budget is gone.
        # Over 20 real domains that cost 81% of the emails. Deferring the extra
        # guesses keeps the batch full of links something actually pointed at.
        items: list[_QueueItem] = []
        deferred: list[_QueueItem] = []
        speculative_taken = 0
        while len(items) < room:
            item = queue.pop()
            if item is None:
                break
            if item.speculative:
                if speculative_taken >= 1 and room > 1:
                    deferred.append(item)
                    continue
                speculative_taken += 1
            items.append(item)
        for item in deferred:                       # put the rest back
            queue.requeue(item)
        if not items:
            break

        # --- fetch the round ----------------------------------------------
        # Policy (SSRF, robots) still runs per URL inside the fetcher; batching
        # only groups the transport and any browser rendering.
        if len(items) == 1:
            fetch_results = [await fetcher.fetch(items[0].url)]
        else:
            fetch_results = await fetcher.fetch_batch([i.url for i in items])

        # --- process in the priority order they were popped ----------------
        for item, fetch_result in zip(items, fetch_results):
            fetched += 1

            if not fetch_result.ok:
                result.pages_failed += 1
                code = fetch_result.status.value
                result.failures[code] = result.failures.get(code, 0) + 1

                if fetch_result.status is FetchStatus.BLOCKED:
                    result.blocked = True
                    result.status = DomainStatus.BLOCKED
                    result.error = "Site returned an anti-bot interstitial."
                    stop_crawl = True
                    break
                if fetch_result.status is FetchStatus.JS_REQUIRED:
                    result.js_required = True
                if fetch_result.status is FetchStatus.ROBOTS_BLOCKED:
                    result.status = DomainStatus.BLOCKED
                    result.error = "Disallowed by robots.txt"
                    stop_crawl = True
                    break
                if fetch_result.status in (FetchStatus.DNS_ERROR, FetchStatus.SSRF_BLOCKED,
                                           FetchStatus.TLS_ERROR):
                    result.status = DomainStatus.FAILED
                    result.error = fetch_result.error
                    stop_crawl = True
                    break

                # One bad URL never ends the round - the rest of the batch is
                # still processed. Only a run of failures ends the domain.
                consecutive_failures += 1
                if consecutive_failures >= 4:
                    result.status = (DomainStatus.FAILED if result.pages_fetched == 0
                                     else DomainStatus.CRAWLED)
                    result.error = result.error or f"Repeated failures ({code})"
                    stop_crawl = True
                    break
                continue

            consecutive_failures = 0
            result.pages_fetched += 1
            result.crawled_urls.append(fetch_result.final_url)

            page = parse(fetch_result.html, fetch_result.final_url)
            extraction = extract_page(page, fetch_result.final_url)
            result.extractions.append(extraction)

            if not result.company_name and extraction.company_name:
                result.company_name = extraction.company_name

            # Relevance is judged from the homepage/first real page we see.
            if len(result.extractions) == 1:
                score, reasons = relevance_for(
                    intent,
                    company_name=extraction.company_name,
                    domain=domain,
                    text=page.text[:5000],
                )
                result.relevance = score
                result.relevance_reasons = reasons

            # Stream: hand this page to the caller now, not at the end of the
            # domain, so progress and leads land as they are found.
            if on_page is not None:
                outcome = on_page(fetch_result.final_url, extraction)
                if asyncio.iscoroutine(outcome):
                    await outcome

            # Newly discovered links join the queue immediately and compete on
            # priority in the next round - a profile page found on /team can be
            # crawled before a lower-value page queued earlier.
            if item.depth < 2 and fetched < limit:
                _enqueue_internal_links(
                    queue,
                    page,
                    fetch_result.final_url,
                    domain=domain,
                    intent_keywords=intent_keywords,
                    depth=item.depth + 1,
                    parent_link_type=item.link_type,
                )

    if result.status is DomainStatus.CRAWLED and result.pages_fetched == 0:
        result.status = DomainStatus.FAILED
        if not result.error:
            result.error = "No pages could be fetched."
    return result


#: A page reached from a team/people listing that looks like one person's page.
#: Worth more than a speculative path guess: the site has told us this person
#: exists, whereas /professionals may simply 404.
PROFILE_FROM_TEAM_BONUS = 15

#: Link types whose children are individual people.
_PEOPLE_PARENTS = (LinkType.TEAM, LinkType.PEOPLE, LinkType.PROFILE)


def _enqueue_internal_links(
    queue: PriorityCrawlQueue,
    page,
    base_url: str,
    *,
    domain: str,
    intent_keywords: tuple[str, ...],
    depth: int,
    max_new: int = 25,
    parent_link_type: LinkType = LinkType.UNKNOWN,
) -> int:
    """Push same-domain links worth visiting. Returns how many were added."""
    candidates = build_candidates(
        page.links(),
        base_url,
        intent_keywords=intent_keywords,
        depth=depth,
        include_same_domain=True,
        include_external=False,
    )
    added = 0
    for candidate in candidates:
        if added >= max_new:
            break
        if candidate.domain != domain:
            continue
        if candidate.link_type in (LinkType.IRRELEVANT, LinkType.SOCIAL):
            continue
        if candidate.relevance < 25:
            continue

        priority = candidate.relevance
        # Section 8: an individual profile discovered on a team page is a
        # confirmed person, and should outrank a guessed /professionals path.
        if parent_link_type in _PEOPLE_PARENTS and _is_person_page(candidate.url, base_url):
            priority = min(100, priority + PROFILE_FROM_TEAM_BONUS)

        if queue.push(
            candidate.url,
            priority,
            depth=depth,
            link_type=candidate.link_type,
            discovered_from=base_url,
        ):
            added += 1
    return added


def _is_person_page(url: str, parent_url: str) -> bool:
    """True when ``url`` looks like one person's page under ``parent_url``.

    Deliberately structural rather than name-based: /team -> /team/jane-doe,
    /our-people -> /our-people/2481. A sibling of the parent (/team -> /careers)
    is not a person page.
    """
    from urllib.parse import urlsplit

    child = (urlsplit(url).path or "/").rstrip("/").lower()
    parent = (urlsplit(parent_url).path or "/").rstrip("/").lower()
    if not child or child == parent:
        return False
    if parent and parent != "/" and child.startswith(parent + "/"):
        return child.count("/") > parent.count("/")
    # A deep path under a people-ish segment, even when the parent was the root.
    segments = [s for s in child.split("/") if s]
    return len(segments) >= 2 and segments[0] in (
        "team", "our-team", "people", "our-people", "attorneys", "lawyers",
        "professionals", "staff", "partners", "leadership", "profile",
        "profiles", "member", "members", "bio", "bios", "person",
    )


def same_site(url: str, domain: str) -> bool:
    """True when the URL belongs to the given registrable domain."""
    return registrable_domain(url) == registrable_domain(domain)


async def crawl_pagination(
    fetcher: Fetcher,
    page,
    base_url: str,
    *,
    max_pages: int,
    intent_keywords: tuple[str, ...] = (),
) -> list[FetchResult]:
    """Follow "next page" links on a directory-style source page.

    A single results page is rarely the whole list; following pagination is
    often the largest single multiplier on final lead count.
    """
    if max_pages <= 0:
        return []
    base_domain = domain_of(base_url)
    seen = {base_url.rstrip("/").lower()}
    found: list[str] = []

    for raw in page.links():
        anchor = (raw.anchor_text or "").strip().lower()
        url = normalize_url(raw.href, base_url)
        if not url or domain_of(url) != base_domain:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        is_next = anchor in ("next", "next page", "›", "»", "→", "more") or anchor.isdigit()
        rel_next = "next" in (raw.rel or "")
        if not (is_next or rel_next):
            continue
        seen.add(key)
        found.append(url)
        if len(found) >= max_pages:
            break

    if not found:
        return []
    return await fetcher.fetch_many(found)
