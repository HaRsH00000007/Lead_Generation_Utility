"""What kind of thing is at the other end of a link?

The distinction that matters most here is between a directory's own *profile*
page and a company's *website*. Chambers Associate lists "King & Spalding" as
``/king-spalding/true-picture/3635/1`` - an internal URL on the directory's
domain. Treating that as the firm's website is wrong twice over: the firm's real
site (``kslaw.com``) never gets crawled, and every contact scraped from the
directory gets attributed to the wrong organisation.

So a link is classified into one of five kinds, and only ``COMPANY_WEBSITE``
ever becomes a crawl target directly. ``DIRECTORY_PROFILE`` becomes a target
only *after* the profile has been fetched and its external website read out.
"""

from __future__ import annotations

import re
from enum import Enum
from urllib.parse import urlsplit

from ..constants import (
    BINARY_EXTENSIONS,
    IRRELEVANT_PATH_TOKENS,
    NON_COMPANY_DOMAINS,
    SOCIAL_DOMAINS,
)
from ..scraper.validators import registrable_domain


class UrlKind(str, Enum):
    DIRECTORY_LISTING = "DIRECTORY_LISTING"   # many businesses on one page
    DIRECTORY_PROFILE = "DIRECTORY_PROFILE"   # one business, on the directory
    COMPANY_WEBSITE = "COMPANY_WEBSITE"       # the business's own domain
    SOCIAL_PROFILE = "SOCIAL_PROFILE"
    IRRELEVANT = "IRRELEVANT"


# Path segments that name a *collection*. A URL ending in one of these is a
# listing, however deep it is.
LISTING_SEGMENTS: frozenset[str] = frozenset({
    "directory", "directories", "listings", "listing", "members",
    "member-directory", "companies", "firms", "law-firms", "businesses",
    "providers", "professionals", "practices", "organisations",
    "organizations", "results", "search", "browse", "categories", "category",
    "index", "all", "a-z", "a-to-z", "sitemap", "archive", "rankings",
    "attorneys", "lawyers", "doctors", "dentists", "agents", "brokers",
    "suppliers", "manufacturers", "vendors", "partners", "chapters",
})

# Words that mark an editorial round-up rather than one business's page.
LISTING_PHRASES: tuple[str, ...] = (
    "top-", "-top-", "best-", "-best-", "leading-", "largest-",
    "-list", "list-of-", "-guide", "guide-to-", "-rankings", "-survey",
    "-surveys", "-report", "-facts", "-figures", "-salaries", "-numbers",
    "-statistics", "-trends", "-markets", "-comparison",
)

# Words that mark a slug as the directory's own editorial content rather than
# a business: /law-firms/law-firm-salaries, /law-firms/worklife-and-benefits.
EDITORIAL_WORDS: frozenset[str] = frozenset({
    "salaries", "salary", "pay", "hours", "benefits", "worklife", "diversity",
    "size", "facts", "figures", "statistics", "stats", "presence", "markets",
    "market", "survey", "surveys", "satisfaction", "retention", "progression",
    "trends", "analysis", "report", "reports", "guide", "guides", "advice",
    "news", "blog", "insights", "opportunities", "probono", "pro", "bono",
    "international", "regional", "overview", "comparison", "timeline",
})

# Segments that mark the page as a single entity's profile.
PROFILE_SEGMENTS: frozenset[str] = frozenset({
    "profile", "profiles", "firm", "company", "business", "biz", "member",
    "organisation", "organization", "org", "listing-detail", "detail",
    "details", "practice", "office", "true-picture", "inside-view",
    "firm-profile", "company-profile", "member-profile", "entry",
    "attorney", "lawyer", "doctor", "dentist", "agent", "provider",
})

# A trailing numeric id is a strong profile signal: /firm/12345, /biz/abc/9981/1
_ID_TAIL_RE = re.compile(r"/\d{2,}(?:/\d{1,3})?/?$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{2,80}$")


def classify_url(
    url: str,
    *,
    source_domain: str = "",
    anchor_text: str = "",
) -> UrlKind:
    """Classify one absolute URL, relative to the directory it was found on.

    ``source_domain`` is the registrable domain of the page the link appeared
    on. Without it, an internal profile cannot be told from an external
    company site, so callers should always pass it.
    """
    if not url:
        return UrlKind.IRRELEVANT

    domain = registrable_domain(url)
    if not domain:
        return UrlKind.IRRELEVANT

    parts = urlsplit(url)
    path = (parts.path or "/").lower().rstrip("/")

    if domain in SOCIAL_DOMAINS:
        return UrlKind.SOCIAL_PROFILE
    if path.endswith(BINARY_EXTENSIONS):
        return UrlKind.IRRELEVANT
    if _is_irrelevant_path(path):
        return UrlKind.IRRELEVANT

    source_domain = (source_domain or "").lower()
    if source_domain and domain != source_domain:
        # A different domain. Aggregators and platform infrastructure are not
        # the prospect's website, however company-shaped the URL looks.
        if domain in NON_COMPANY_DOMAINS:
            return UrlKind.IRRELEVANT
        return UrlKind.COMPANY_WEBSITE

    if not source_domain:
        return UrlKind.COMPANY_WEBSITE if domain not in NON_COMPANY_DOMAINS else UrlKind.IRRELEVANT

    # --- same domain as the directory: listing or profile? ----------------
    segments = [s for s in path.split("/") if s]
    if not segments:
        return UrlKind.DIRECTORY_LISTING       # the directory's home page

    last = segments[-1]

    # An editorial round-up ("new-yorks-top-law-firms") is a listing even
    # though it sits under /law-firms/.
    if any(phrase in f"-{last}-" for phrase in LISTING_PHRASES):
        return UrlKind.DIRECTORY_LISTING
    if last in LISTING_SEGMENTS:
        return UrlKind.DIRECTORY_LISTING

    if _ID_TAIL_RE.search(path):
        return UrlKind.DIRECTORY_PROFILE
    if any(segment in PROFILE_SEGMENTS for segment in segments):
        return UrlKind.DIRECTORY_PROFILE

    # A collection segment followed by a slug is that collection's detail page:
    # /law-firms/kirkland-ellis, /members/acme-corp. But the same shape also
    # carries the directory's editorial pages - /law-firms/firms-by-size,
    # /law-firms/law-firm-salaries - so a slug built out of collection or
    # editorial words is a listing, not a business.
    if len(segments) >= 2 and segments[-2] in LISTING_SEGMENTS and _SLUG_RE.match(last):
        words = set(last.split("-"))
        if words & LISTING_SEGMENTS or words & EDITORIAL_WORDS:
            return UrlKind.DIRECTORY_LISTING
        return UrlKind.DIRECTORY_PROFILE

    # Anything else on the directory's own domain is treated as a listing, not
    # a profile. Guessing from anchor text alone was tried and is too eager -
    # it reads editorial pages like /where-to-start/pro-bono as firm profiles,
    # and every false profile costs a fetch from the run's budget.
    return UrlKind.DIRECTORY_LISTING


def is_profile_url(url: str, *, source_domain: str = "", anchor_text: str = "") -> bool:
    return classify_url(url, source_domain=source_domain, anchor_text=anchor_text) is UrlKind.DIRECTORY_PROFILE


def _is_irrelevant_path(path: str) -> bool:
    if not path or path == "/":
        return False
    return any(token in path for token in IRRELEVANT_PATH_TOKENS)


# Navigation labels that are never a business name.
_NAV_WORDS = frozenset({
    "home", "about", "about us", "contact", "contact us", "search", "login",
    "sign in", "register", "menu", "more", "read more", "learn more", "next",
    "previous", "back", "top", "news", "blog", "events", "guides", "help",
    "privacy", "terms", "sitemap", "faq", "faqs", "resources", "services",
    "products", "pricing", "careers", "jobs", "apply", "donate", "join",
    "subscribe", "newsletter", "share", "print", "download", "view all",
    "see all", "browse", "directory", "listings", "members", "practice areas",
    "career moves", "extras", "law firms", "becoming a lawyer",
})


def _looks_like_a_name(text: str) -> bool:
    value = re.sub(r"\s+", " ", (text or "")).strip()
    if len(value) < 3 or len(value) > 90:
        return False
    if value.lower() in _NAV_WORDS:
        return False
    if not re.search(r"[A-Za-z]{2}", value):
        return False
    # Names are short phrases, not sentences.
    return len(value.split()) <= 8


__all__ = ["UrlKind", "classify_url", "is_profile_url"]
