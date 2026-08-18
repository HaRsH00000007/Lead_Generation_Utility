"""Recognise search-engine result URLs and read the query out of them.

A search URL is treated purely as a statement of *what the user is looking for*.
The engine is never fetched or crawled: we take the query string the user
already typed and hand it to a discovery provider.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote_plus, urlsplit

from .models import SearchEngine

# host pattern -> engine. Matched against the registrable domain so every
# regional variant (google.co.uk, google.com.au, ...) is covered.
ENGINE_PATTERNS: tuple[tuple[re.Pattern, SearchEngine], ...] = (
    (re.compile(r"^google\.[a-z.]{2,7}$"), SearchEngine.GOOGLE),
    (re.compile(r"^bing\.[a-z.]{2,7}$"), SearchEngine.BING),
    (re.compile(r"^duckduckgo\.com$"), SearchEngine.DUCKDUCKGO),
    (re.compile(r"^(?:search\.)?yahoo\.[a-z.]{2,7}$"), SearchEngine.YAHOO),
    (re.compile(r"^ecosia\.org$"), SearchEngine.ECOSIA),
    (re.compile(r"^search\.brave\.com$"), SearchEngine.BRAVE),
    (re.compile(r"^brave\.com$"), SearchEngine.BRAVE),
    (re.compile(r"^startpage\.com$"), SearchEngine.STARTPAGE),
    (re.compile(r"^yandex\.[a-z.]{2,7}$"), SearchEngine.YANDEX),
    (re.compile(r"^baidu\.com$"), SearchEngine.BAIDU),
)

# Query parameter that carries the phrase, per engine. 'q' covers most.
QUERY_PARAMS: dict[SearchEngine, tuple[str, ...]] = {
    SearchEngine.GOOGLE: ("q", "as_q", "query"),
    SearchEngine.BING: ("q",),
    SearchEngine.DUCKDUCKGO: ("q",),
    SearchEngine.YAHOO: ("p", "q"),
    SearchEngine.ECOSIA: ("q",),
    SearchEngine.BRAVE: ("q",),
    SearchEngine.STARTPAGE: ("query", "q"),
    SearchEngine.YANDEX: ("text", "q"),
    SearchEngine.BAIDU: ("wd", "word", "q"),
}

# Paths that indicate a results page rather than the engine's homepage.
SEARCH_PATHS = (
    "/search", "/webhp", "/imghp", "/results", "/serp", "/web", "/s",
    "/sp/search", "/do/search", "/", "",
)


def detect_engine(url: str) -> SearchEngine:
    """Which search engine this URL belongs to, if any."""
    from ..scraper.validators import registrable_domain

    domain = registrable_domain(url)
    if not domain:
        return SearchEngine.UNKNOWN
    for pattern, engine in ENGINE_PATTERNS:
        if pattern.match(domain):
            return engine
    return SearchEngine.UNKNOWN


def extract_query(url: str, engine: SearchEngine | None = None) -> str:
    """The search phrase carried in the URL. '' when there isn't one.

    Handles URL encoding and '+' as space, and ignores the long tracking
    parameters engines append (sca_esv, gs_lcrp, ved, ei, sourceid, ...).
    """
    engine = engine or detect_engine(url)
    parts = urlsplit(url)
    if not parts.query:
        return ""

    params = parse_qs(parts.query, keep_blank_values=False)
    candidates = QUERY_PARAMS.get(engine, ("q",))
    for key in candidates:
        for raw in params.get(key, []):
            value = _clean(raw)
            if value:
                return value
    return ""


def _clean(raw: str) -> str:
    if not raw:
        return ""
    # parse_qs already turns '+' into ' ' and percent-decodes, but be explicit
    # so this function is safe to call on a raw parameter value too.
    value = unquote_plus(raw) if "%" in raw or "+" in raw else raw
    value = value.replace(" ", " ")
    value = re.sub(r"\s+", " ", value).strip()
    # A query is words, not a base64 tracking blob.
    if len(value) < 2 or len(value) > 300:
        return ""
    if not re.search(r"[A-Za-z]{2}", value):
        return ""
    return value


def is_search_results_url(url: str) -> bool:
    """True when this is a search engine results page carrying a query."""
    engine = detect_engine(url)
    if engine is SearchEngine.UNKNOWN:
        return False
    path = (urlsplit(url).path or "/").rstrip("/") or "/"
    if path not in SEARCH_PATHS and not path.startswith("/search"):
        return False
    return bool(extract_query(url, engine))


def parse_search_url(url: str) -> tuple[SearchEngine, str]:
    """(engine, query). engine is UNKNOWN and query '' when not a search URL."""
    engine = detect_engine(url)
    if engine is SearchEngine.UNKNOWN:
        return SearchEngine.UNKNOWN, ""
    return engine, extract_query(url, engine)
