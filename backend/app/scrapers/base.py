"""The scraper base class.

Every source is mined by a scraper. They all share the same loop - fetch,
parse, pull businesses out, follow pagination - and differ only in how they
read a page. Subclasses override :meth:`parse_listing` (and occasionally
:meth:`should_paginate`); everything else is inherited.

A scraper never decides policy. Robots, rate limits, redirect caps and SSRF
protection all live in the :class:`Fetcher` it is given, so a scraper cannot
accidentally opt out of them.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from selectolax.parser import Node

from ..config import Settings, settings as default_settings
from ..constants import NON_COMPANY_DOMAINS, SOCIAL_DOMAINS
from ..discovery.models import (
    BusinessCandidate,
    DiscoveryResult,
    ScraperType,
    SourceDefinition,
    SourceType,
    StructuredIntent,
)
from ..scraper.extractor import PHONE_RE, extract_page, normalize_phone
from ..scraper.fetcher import Fetcher, FetchResult
from ..scraper.links import domain_of, is_company_candidate, normalize_url
from ..scraper.parser import ParsedPage, collapse_whitespace, node_text, parse
from ..scraper.validators import registrable_domain
from .pagination import paginate

logger = logging.getLogger(__name__)

# Headings inside a listing card, most specific first.
_CARD_HEADING_SELECTORS = (
    "h1", "h2", "h3", "h4", "h5",
    ".name", ".title", ".business-name", ".company-name", ".firm-name",
    "[itemprop='name']", "strong", "b",
)

# Anchor text that names a link's purpose rather than the business.
_GENERIC_ANCHOR = frozenset({
    "website", "visit website", "view website", "web site", "homepage",
    "home page", "more", "read more", "learn more", "view profile",
    "see profile", "view details", "details", "profile", "contact",
    "contact us", "email", "call", "directions", "map", "click here",
    "view", "open", "link", "url", "www",
})

_POSTCODE_RE = re.compile(
    r"\b(\d{5}(?:-\d{4})?|[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.I
)
_ADDRESS_HINT_RE = re.compile(
    r"\d{1,6}\s+[A-Za-z][A-Za-z.\s]{2,40}\b"
    r"(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|way|"
    r"court|ct|plaza|square|sq|suite|ste|floor|fl)\b",
    re.I,
)


class BaseScraper:
    """Fetch a source page and turn it into business candidates."""

    scraper_type: ScraperType = ScraperType.GENERIC
    #: Cards below this many characters are page furniture, not listings.
    min_card_text: int = 12
    #: Hard ceiling on candidates from a single page, to bound memory.
    max_candidates_per_page: int = 300
    #: Also harvest contacts printed on the listing page itself.
    collect_contacts: bool = True

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        config: Settings | None = None,
        definition: SourceDefinition | None = None,
        intent: StructuredIntent | None = None,
    ):
        self.fetcher = fetcher
        self.config = config or default_settings
        self.definition = definition
        self.intent = intent or StructuredIntent()

    # -- naming -----------------------------------------------------------
    @property
    def source_name(self) -> str:
        return self.definition.name if self.definition else ""

    @property
    def source_type(self) -> SourceType:
        return self.definition.source_type if self.definition else SourceType.UNKNOWN

    # -- the shared loop --------------------------------------------------
    async def discover(
        self,
        url: str,
        *,
        max_pages: int = 1,
        should_stop=None,
    ) -> DiscoveryResult:
        """Scrape ``url`` and up to ``max_pages - 1`` further pages of it.

        Never raises for an unreachable page: a blocked or broken source is
        reported on the result so the run can continue and the operator can
        see exactly which sources failed and why.
        """
        result = DiscoveryResult(source_name=self.source_name or registrable_domain(url),
                                 source_url=url)
        pending = [url]
        visited: set[str] = set()

        while pending and result.pages_processed < max(1, max_pages):
            if should_stop is not None and should_stop():
                break
            current = pending.pop(0)
            key = current.rstrip("/").lower()
            if key in visited:
                continue
            visited.add(key)

            fetch = await self.fetcher.fetch(current)
            if not fetch.ok:
                self._record_failure(result, fetch)
                # A first-page failure is fatal for this source; a later page
                # failing just ends the pagination walk.
                if result.pages_processed == 0:
                    break
                continue

            page = parse(fetch.html, fetch.final_url)
            result.pages_processed += 1

            try:
                found = self.parse_listing(page, fetch.final_url)
            except Exception as exc:  # a malformed page must not kill the run
                logger.warning("parse_listing failed for %s: %s", fetch.final_url, exc)
                found = []

            result.businesses.extend(found[: self.max_candidates_per_page])

            # The page is already in memory, so harvesting any contact details
            # printed directly on the listing costs nothing extra.
            if self.collect_contacts:
                try:
                    extraction = extract_page(page, fetch.final_url)
                    if extraction.emails or extraction.people:
                        result.extractions.append(extraction)
                except Exception as exc:
                    logger.warning("extract_page failed for %s: %s", fetch.final_url, exc)

            # The plan is recomputed on every fetched page, against the whole
            # remaining page budget rather than budget-minus-queue: a queue
            # built from page 1 alone would otherwise pin ``remaining`` at 0
            # and silently discard the pagination links every later page
            # reveals. The queue may briefly hold more URLs than the budget -
            # the loop condition still caps the pages actually fetched, and
            # the surplus is what keeps the walk going when a synthesised
            # page turns out not to exist.
            remaining = max(1, max_pages) - result.pages_processed
            if remaining > 0 and self.should_paginate(page, fetch.final_url):
                queued = {url.rstrip("/").lower() for url in pending}
                for next_url in paginate(page, fetch.final_url, limit=remaining):
                    next_key = next_url.rstrip("/").lower()
                    if next_key not in visited and next_key not in queued:
                        queued.add(next_key)
                        pending.append(next_url)
                        result.next_urls.append(next_url)

        return result

    def _record_failure(self, result: DiscoveryResult, fetch: FetchResult) -> None:
        code = fetch.status.value
        if code in ("ROBOTS_BLOCKED", "BLOCKED", "HTTP_403", "HTTP_429"):
            result.blocked = True
        result.error = code
        logger.info("source.page_failed url=%s status=%s", fetch.url, code)

    # -- override points --------------------------------------------------
    def parse_listing(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        """Businesses on this page. Subclasses override this and nothing else."""
        raise NotImplementedError

    def should_paginate(self, page: ParsedPage, url: str) -> bool:
        if self.definition is not None and not self.definition.supports_pagination:
            return False
        return True

    # -- shared helpers ---------------------------------------------------
    def make_candidate(self, **kwargs) -> BusinessCandidate:
        """A candidate stamped with this scraper's source identity."""
        kwargs.setdefault("source_name", self.source_name)
        kwargs.setdefault("source_type", self.source_type)
        return BusinessCandidate(**kwargs)

    def card_name(self, card: Node, text: str = "") -> str:
        """The business name for a listing card.

        Headings win over anchors, because an anchor is as likely to say
        "Visit website" as it is to name the firm.
        """
        for selector in _CARD_HEADING_SELECTORS:
            for node in _css(card, selector):
                value = collapse_whitespace(node_text(node, 200))
                if _plausible_name(value):
                    return value[:200]

        for anchor in _css(card, "a"):
            value = collapse_whitespace(node_text(anchor, 200))
            if _plausible_name(value):
                return value[:200]

        # Fall back to the first line of the card's own text.
        first_line = collapse_whitespace((text or node_text(card, 300)).split("  ")[0])
        return first_line[:200] if _plausible_name(first_line) else ""

    def card_links(self, card: Node, base_url: str) -> tuple[str, str]:
        """(profile_url, website_url) for a listing card.

        The profile URL stays on the directory; the website URL leaves it for
        the company's own domain. Social profiles and platform links are
        neither, and are discarded here rather than crawled later.
        """
        base_domain = domain_of(base_url)
        profile_url = ""
        website_url = ""
        best_website_score = -1

        for anchor in _css(card, "a"):
            href = anchor.attributes.get("href") or ""
            url = normalize_url(href, base_url)
            if not url:
                continue
            domain = domain_of(url)
            if not domain:
                continue

            if domain == base_domain:
                if not profile_url and _is_profile_path(url):
                    profile_url = url
                continue

            if domain in SOCIAL_DOMAINS or domain in NON_COMPANY_DOMAINS:
                continue
            if not is_company_candidate(url):
                continue

            score = _website_score(anchor, url)
            if score > best_website_score:
                best_website_score, website_url = score, url

        # A directory that links every listing internally still gives us a
        # usable profile URL even when the path looks nothing like a profile.
        if not profile_url:
            for anchor in _css(card, "a"):
                url = normalize_url(anchor.attributes.get("href") or "", base_url)
                if url and domain_of(url) == base_domain and urlsplit(url).path not in ("", "/"):
                    profile_url = url
                    break

        return profile_url, website_url

    def card_contact(self, text: str) -> tuple[str, str, str]:
        """(phone, address, postal_code) read from a card's visible text."""
        phone = ""
        match = PHONE_RE.search(text or "")
        if match:
            phone = normalize_phone(match.group(0))

        address = ""
        hit = _ADDRESS_HINT_RE.search(text or "")
        if hit:
            address = collapse_whitespace(text[hit.start(): hit.start() + 160])

        postal = ""
        code = _POSTCODE_RE.search(text or "")
        if code:
            postal = code.group(1).upper()

        return phone, address[:200], postal[:16]

    def score_candidate(self, candidate: BusinessCandidate, text: str = "") -> None:
        """Attach relevance to a candidate, in place.

        With no intent to compare against we leave the neutral default rather
        than inventing a preference.
        """
        from ..scraper.source_analyzer import INDUSTRY_MAP

        if self.intent.is_empty:
            candidate.relevance = 50
            candidate.relevance_reasons = ["no_intent"]
            return

        haystack = " ".join(
            filter(None, [candidate.company_name, candidate.category,
                          candidate.domain.replace("-", " ").replace(".", " "),
                          candidate.address, text[:2000]])
        ).lower()

        score = 30
        reasons: list[str] = []

        if self.intent.industry:
            terms = INDUSTRY_MAP.get(self.intent.industry, ())
            hits = sum(1 for term in terms if term in haystack)
            if hits:
                score += min(30, 12 * hits)
                reasons.append("industry_match")

        hits = sum(1 for kw in self.intent.keywords if kw and kw in haystack)
        if hits:
            score += min(20, 8 * hits)
            reasons.append("keyword_match")

        if self.intent.city and self.intent.city in haystack:
            score += 18
            reasons.append("location_match")
        elif self.intent.state and re.search(rf"\b{re.escape(self.intent.state)}\b", haystack, re.I):
            score += 10
            reasons.append("state_match")

        if candidate.website_url:
            score += 8
            reasons.append("has_website")

        candidate.relevance = max(0, min(100, score))
        candidate.relevance_reasons = reasons or ["no_signal"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _css(node: Node, selector: str) -> list[Node]:
    try:
        return node.css(selector)
    except Exception:
        return []


def _plausible_name(value: str) -> bool:
    """A business name, not a button label or a paragraph."""
    value = (value or "").strip()
    if len(value) < 2 or len(value) > 160:
        return False
    if value.lower() in _GENERIC_ANCHOR:
        return False
    if not re.search(r"[A-Za-z]{2}", value):
        return False
    # Sentences are descriptions, not names.
    return len(value.split()) <= 14


def _is_profile_path(url: str) -> bool:
    path = (urlsplit(url).path or "").lower()
    if path in ("", "/"):
        return False
    tokens = ("/profile", "/member", "/business", "/company", "/firm", "/listing",
              "/biz", "/attorney", "/lawyer", "/doctor", "/dentist", "/practice",
              "/detail", "/directory/", "/agent", "/provider")
    return any(token in path for token in tokens) or path.count("/") >= 2


def _website_score(anchor: Node, url: str) -> int:
    """How likely an external link is to be the business's own site."""
    text = collapse_whitespace(node_text(anchor, 80)).lower()
    rel = (anchor.attributes.get("rel") or "").lower()
    score = 50
    if text in ("website", "visit website", "view website", "homepage", "web site"):
        score += 30
    if "nofollow" in rel or "sponsored" in rel:
        score += 10          # directories mark outbound listing links nofollow
    if text.startswith("www.") or text.startswith("http"):
        score += 20
    path = urlsplit(url).path or "/"
    if path in ("", "/"):
        score += 15          # a bare domain is the company's home page
    return score


__all__ = ["BaseScraper"]
