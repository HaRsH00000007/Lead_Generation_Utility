"""Classify whatever the user typed, before anything is fetched.

Three outcomes:

* ``SEARCH_QUERY``   - plain text ("immigration law firms in New York City").
                       Goes straight to the discovery engine.
* ``SEARCH_URL``     - a search-engine results URL. We read the query out of the
                       ``q`` parameter and **never request the page**. The engine
                       is not crawled and no access control is circumvented.
* ``DIRECT_WEBPAGE`` - an ordinary page, fetched and mined for company links.
                       One input may list several such pages (newline- or
                       comma-separated); they are crawled in one run and their
                       company domains are merged and de-duplicated.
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


#: What separates one pasted entry from the next. Newlines are the obvious
#: one; commas and semicolons are what a spreadsheet column pastes as.
_ENTRY_SEPARATORS = re.compile(r"[\r\n,;]+")
_WHITESPACE = re.compile(r"\s+")

#: List decoration to strip off a pasted line: "1. ", "- ", "* ", quotes,
#: angle brackets, and a trailing comma or full stop.
_LEADING_JUNK = re.compile(r"^(?:[-*•]\s*|\d{1,3}[.)]\s*)+")
_WRAPPING = "'\"<>[]()"


def _clean_part(part: str) -> str:
    """Strip list decoration from one pasted entry."""
    value = _LEADING_JUNK.sub("", part.strip())
    value = value.strip(_WRAPPING).strip()
    # A trailing comma or full stop is punctuation from the paste, not path.
    return value.rstrip(".,;").strip()


def split_urls(raw: str) -> list[str]:
    """Break a paste into individual entries, in the order they were given.

    Lines split first, then a line splits on spaces only when it actually
    holds several URLs. That distinction matters for the error message: a line
    of prose stays one entry the user can be told about by name, instead of
    being scattered into a skip row per word.

    Duplicates are removed (case-insensitively) because pasting the same
    directory twice should not crawl it twice. Nothing is validated here -
    that is the caller's job, so an unusable line survives to be reported.
    """
    seen: set[str] = set()
    parts: list[str] = []

    for line in _ENTRY_SEPARATORS.split(raw or ""):
        line = line.strip()
        if not line:
            continue
        tokens = [t for t in (_clean_part(t) for t in _WHITESPACE.split(line)) if t]
        if sum(1 for t in tokens if looks_like_url(t)) > 1:
            entries = tokens            # several URLs typed on one line
        else:
            entries = [_clean_part(line)]

        for value in entries:
            key = value.lower()
            if not value or key in seen:
                continue
            seen.add(key)
            parts.append(value)
    return parts


def analyze_source_urls(values: list[str]) -> ParsedSource:
    """Classify a list of pasted URLs into one crawlable multi-source input.

    Every entry is judged on its own. A line that is not a URL, or is a search
    engine we will not crawl, is recorded in ``skipped`` with the reason and
    the rest of the run continues - one bad line in a list of thirty should not
    cost the user the other twenty-nine. The input is only INVALID when nothing
    at all survives.
    """
    urls: list[str] = []
    skipped: list[dict] = []
    first: ParsedSource | None = None

    for value in values:
        if not looks_like_url(value):
            skipped.append({"url": value, "reason": "Not a URL."})
            continue
        parsed = analyze_source_url(value)
        if parsed.kind is InputKind.INVALID:
            skipped.append({"url": value, "reason": parsed.error or "Not a usable URL."})
            continue
        if parsed.kind is InputKind.SEARCH_URL:
            skipped.append({
                "url": value,
                "reason": (
                    f"{parsed.engine.label} results pages are never crawled. Paste it on "
                    "its own to run it as a search query instead."
                ),
            })
            continue
        if parsed.url in urls:
            continue
        urls.append(parsed.url)
        first = first or parsed

    if not urls:
        detail = skipped[0]["reason"] if len(skipped) == 1 else ""
        return ParsedSource(
            url="",
            kind=InputKind.INVALID,
            skipped=skipped,
            error=(
                f"None of the {len(skipped)} entries can be crawled. {detail}".strip()
                if skipped
                else "Enter at least one public URL."
            ),
        )

    return ParsedSource(
        url=urls[0],
        urls=urls,
        kind=InputKind.DIRECT_WEBPAGE,
        skipped=skipped,
    )


def analyze_input(raw: str) -> ParsedSource:
    """Route any user input to the right handler."""
    value = (raw or "").strip()
    if not value:
        return ParsedSource(url="", kind=InputKind.INVALID, error="Enter a search query or a URL.")

    parts = split_urls(value)
    if len(parts) > 1 and all(looks_like_url(part) for part in parts):
        # Several URLs and nothing else: the user pasted a list of sources, not
        # a phrase. A phrase never survives this check - its words are not URLs.
        return analyze_source_urls(parts)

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
    one instead of quietly searching for it, and accepts several URLs at once
    separated by newlines, commas or spaces.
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
        parts = split_urls(value)
        if len(parts) > 1:
            # More than one entry means a list. A stray line that is not a URL
            # is reported by name rather than being fatal, so the usable ones
            # still run. A single phrase never reaches here - it is one entry,
            # and falls through to the "that is not a URL" answer below.
            return analyze_source_urls(parts)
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
    "analyze_source_urls",
    "split_urls",
    "looks_like_url",
    "route_input",
    "intent_from_query",
    "looks_like_url",
    "is_search_results_url",
    "ParsedSource",
    "InputKind",
    "SearchEngine",
]
