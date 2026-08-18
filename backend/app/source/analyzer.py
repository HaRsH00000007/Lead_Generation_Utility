"""Classify whatever the user typed, before anything is fetched.

Three outcomes:

* ``SEARCH_QUERY``   - plain text ("immigration law firms in New York City").
                       Goes straight to the discovery engine.
* ``SEARCH_URL``     - a search-engine results URL. We read the query out of the
                       ``q`` parameter and **never request the page**. The engine
                       is not crawled and no access control is circumvented.
* ``DIRECT_WEBPAGE`` - an ordinary page, fetched and mined for company links.
"""

from __future__ import annotations

import re

from ..discovery.models import InputKind, StructuredIntent
from ..discovery.query_parser import parse_query
from ..scraper.validators import UrlValidationError, normalize_input_url
from .models import ParsedSource, SearchEngine
from .search_url import detect_engine, extract_query, is_search_results_url

# A bare hostname with a TLD and no spaces, e.g. "example.com/directory".
_URL_LIKE = re.compile(
    r"^(?:https?://|//)?[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)+"
    r"(?::\d{2,5})?(?:[/?#]\S*)?$",
    re.I,
)


def looks_like_url(raw: str) -> bool:
    """True when the input is a URL rather than a search phrase."""
    value = (raw or "").strip()
    if not value or " " in value.strip():
        # A space means prose. ("example.com /x" is not a URL anyone pastes.)
        return value.lower().startswith(("http://", "https://"))
    if value.lower().startswith(("http://", "https://", "//")):
        return True
    return bool(_URL_LIKE.match(value)) and "." in value.split("/", 1)[0]


def analyze_input(raw: str) -> ParsedSource:
    """Route any user input to the right handler."""
    value = (raw or "").strip()
    if not value:
        return ParsedSource(url="", kind=InputKind.INVALID, error="Enter a search query or a URL.")

    if not looks_like_url(value):
        return ParsedSource(
            url="",
            kind=InputKind.SEARCH_QUERY,
            query=value,
            intent=parse_query(value),
        )
    return analyze_source_url(value)


def analyze_source_url(raw_url: str) -> ParsedSource:
    """Classify a URL: search-engine results page, or a page to crawl."""
    try:
        url = normalize_input_url(raw_url)
    except UrlValidationError as exc:
        return ParsedSource(url=raw_url or "", kind=InputKind.INVALID, error=str(exc))

    engine = detect_engine(url)
    if engine is not SearchEngine.UNKNOWN:
        query = extract_query(url, engine)
        if query:
            return ParsedSource(
                url=url,
                kind=InputKind.SEARCH_URL,
                engine=engine,
                query=query,
                intent=parse_query(query),
            )
        return ParsedSource(
            url=url,
            kind=InputKind.INVALID,
            engine=engine,
            error=(
                f"That looks like a {engine.label} URL but it carries no search query. "
                "Run the search first, then copy the URL from the results page - or just "
                "type what you are looking for."
            ),
        )

    return ParsedSource(url=url, kind=InputKind.DIRECT_WEBPAGE)


def route_input(raw: str, input_type: str = "auto") -> ParsedSource:
    """Classify input, honouring an explicit choice from the UI.

    ``auto`` detects; ``query`` forces the text to be treated as a search
    phrase even when it looks like a URL; ``url`` refuses a value that is not
    one instead of quietly searching for it.
    """
    value = (raw or "").strip()
    mode = (input_type or "auto").strip().lower()

    if mode == "query":
        if not value:
            return ParsedSource(kind=InputKind.INVALID, error="Enter a search query.")
        # A search URL typed while "Search Query" is selected still means "use
        # this query" - so read the query out of it rather than searching for
        # the URL string itself.
        if looks_like_url(value):
            parsed = analyze_source_url(value)
            if parsed.kind is InputKind.SEARCH_URL:
                return parsed
        return ParsedSource(kind=InputKind.SEARCH_QUERY, query=value, intent=parse_query(value))

    if mode == "url":
        if not looks_like_url(value):
            return ParsedSource(
                url=value,
                kind=InputKind.INVALID,
                error="That is not a URL. Switch the input type to Search Query, or paste a "
                      "full https:// address.",
            )
        return analyze_source_url(value)

    return analyze_input(value)


def intent_from_query(query: str) -> StructuredIntent:
    """Convenience re-export so callers need only one import."""
    return parse_query(query)


__all__ = [
    "analyze_input",
    "analyze_source_url",
    "route_input",
    "intent_from_query",
    "looks_like_url",
    "is_search_results_url",
    "ParsedSource",
    "InputKind",
    "SearchEngine",
]
