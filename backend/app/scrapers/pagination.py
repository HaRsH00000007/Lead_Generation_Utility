"""Finding page 2..N of a listing.

Pagination is the single largest multiplier on lead volume: a directory that
shows 20 firms per page over 50 pages holds 1,000 businesses, and stopping at
page 1 throws away 98% of it. This module finds the next pages three ways,
in order of trustworthiness:

1. ``rel="next"`` - an explicit statement by the site itself.
2. Anchor text and URL shape - "Next", "»", "/page/3", "?page=3".
3. Synthesis - when a paginated URL pattern is proven by (1) or (2), the
   remaining pages are generated arithmetically instead of needing a link.

Synthesis only ever extends a pattern the site actually used. We never invent
``?page=2`` for a URL that showed no sign of being paginated.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..scraper.links import domain_of, normalize_url
from ..scraper.parser import ParsedPage

# Query parameters that carry a page number or a record offset.
PAGE_PARAMS: tuple[str, ...] = ("page", "p", "pg", "pagenum", "page_number", "pageindex")
OFFSET_PARAMS: tuple[str, ...] = ("start", "offset", "from", "skip", "b")

# /page/3, /p/3, /pages/3 - a page number embedded in the path.
PATH_PAGE_RE = re.compile(r"(/(?:page|p|pages|pg)/)(\d{1,4})(/?)$", re.I)

# Anchor text that means "the next page".
NEXT_TEXT = frozenset({
    "next", "next page", "next »", "next >", "older", "older posts",
    "›", "»", "→", ">", ">>", "load more", "show more", "more results",
    "view more", "see more", "continue",
})

# Anchor text that means "the last page" - useful because it reveals the
# total page count in one hop.
LAST_TEXT = frozenset({"last", "last page", "»»", "end"})

# Rel values that indicate forward navigation.
NEXT_REL = frozenset({"next"})


def _query_dict(url: str) -> dict[str, str]:
    return {k.lower(): v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)}


def page_number_of(url: str) -> int | None:
    """The page this URL represents, or None when it is not paginated."""
    match = PATH_PAGE_RE.search(urlsplit(url).path)
    if match:
        try:
            return int(match.group(2))
        except ValueError:
            return None
    params = _query_dict(url)
    for key in PAGE_PARAMS:
        if key in params and params[key].isdigit():
            return int(params[key])
    return None


def offset_of(url: str) -> tuple[str, int] | None:
    """(param_name, offset) when the URL paginates by record offset."""
    params = _query_dict(url)
    for key in OFFSET_PARAMS:
        value = params.get(key, "")
        if value.isdigit():
            return key, int(value)
    return None


def is_paginated(url: str) -> bool:
    return page_number_of(url) is not None or offset_of(url) is not None


def with_page(url: str, number: int, *, offset_step: int | None = None) -> str:
    """The same URL pointing at a different page number.

    Returns '' when the URL carries no page marker to change - the caller must
    not guess a pagination scheme the site never demonstrated.

    ``offset_step`` is the proven records-per-page for offset-based URLs,
    measured as the difference between two observed offsets. Without it the
    template's own offset is read as one page's worth - correct only when the
    template is page 2 - and a template at offset 0 yields nothing at all,
    because a zero step would generate the same URL forever.
    """
    if number < 1:
        return ""
    parts = urlsplit(url)

    match = PATH_PAGE_RE.search(parts.path)
    if match:
        new_path = parts.path[: match.start()] + f"{match.group(1)}{number}{match.group(3)}"
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, ""))

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    for index, (key, value) in enumerate(pairs):
        if key.lower() in PAGE_PARAMS and value.isdigit():
            pairs[index] = (key, str(number))
            return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))

    # Offset-based: step by the proven size, falling back to the size implied
    # by reading the template as page 2. The fallback is a documented guess -
    # a template at "?start=40" that is really page 3 makes every synthesised
    # offset twice too large - which is why callers that have seen two offset
    # links pass the measured ``offset_step`` instead.
    found = offset_of(url)
    if found:
        key, current = found
        step = offset_step if offset_step else (current if current else 0)
        if step > 0:
            for index, (name, value) in enumerate(pairs):
                if name.lower() == key:
                    pairs[index] = (name, str(step * (number - 1)))
                    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))
    return ""


def discover_pagination(
    page: ParsedPage,
    base_url: str,
    *,
    limit: int = 10,
    same_domain_only: bool = True,
) -> list[str]:
    """Next-page URLs linked from this page, in the order they should be fetched.

    Only forward pages are returned: a "page 2" link found while sitting on
    page 5 is a backward jump we have already covered.
    """
    ordered, _ = _discover(page, base_url, limit=limit, same_domain_only=same_domain_only)
    return ordered


def _discover(
    page: ParsedPage,
    base_url: str,
    *,
    limit: int,
    same_domain_only: bool,
) -> tuple[list[str], int | None]:
    """(next-page URLs, last page number when a "last" link declared one)."""
    if limit <= 0:
        return [], None

    base_domain = domain_of(base_url)
    current = page_number_of(base_url) or 1
    seen = {base_url.rstrip("/").lower()}

    explicit: list[str] = []   # rel=next / "Next" text - highest confidence
    numbered: list[tuple[int, str]] = []
    known_last: int | None = None   # the total page count, when a "Last" link states it

    for raw in page.links():
        url = normalize_url(raw.href, base_url)
        if not url:
            continue
        if same_domain_only and domain_of(url) != base_domain:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue

        anchor = (raw.anchor_text or "").strip().lower()
        rel = " ".join(raw.rel).lower() if isinstance(raw.rel, (list, tuple)) else str(raw.rel or "").lower()
        rel_tokens = set(rel.replace(",", " ").split())

        number = page_number_of(url)

        if rel_tokens & NEXT_REL or anchor in NEXT_TEXT:
            seen.add(key)
            explicit.append(url)
            continue

        if anchor in LAST_TEXT and number and number > current:
            seen.add(key)
            numbered.append((number, url))
            known_last = max(known_last or 0, number)
            continue

        # A bare number that is also a page number on this same URL shape.
        if number is not None and number > current and (anchor.isdigit() or is_paginated(url)):
            seen.add(key)
            numbered.append((number, url))

    numbered.sort(key=lambda item: item[0])
    ordered = explicit + [url for _, url in numbered]
    return ordered[:limit], known_last


def synthesize_pagination(
    template_url: str,
    *,
    start: int = 2,
    count: int = 8,
    known_last: int | None = None,
    offset_step: int | None = None,
) -> list[str]:
    """Generate page URLs arithmetically from a proven paginated URL.

    ``template_url`` must already contain a page marker - typically the "next"
    link the site gave us. Returns [] otherwise, so an unpaginated URL can
    never be turned into a fabricated page sequence. ``known_last`` caps the
    range: pages past the end the site declared are never generated.
    """
    if count <= 0 or not is_paginated(template_url):
        return []
    last = start + count - 1
    if known_last is not None:
        last = min(last, known_last)
    out: list[str] = []
    for number in range(start, last + 1):
        url = with_page(template_url, number, offset_step=offset_step)
        if url:
            out.append(url)
    return out


def _infer_offset_step(urls: list[str]) -> int | None:
    """The records-per-page of an offset scheme, measured from the links.

    Two observed offsets prove the step ("start=20" and "start=40" step by
    20). One observation proves nothing: the template could be any page, so
    the caller falls back to :func:`with_page`'s documented guess instead.
    """
    offsets = sorted({found[1] for url in urls if (found := offset_of(url))})
    if len(offsets) < 2:
        return None
    return min(b - a for a, b in zip(offsets, offsets[1:]))


def paginate(
    page: ParsedPage,
    base_url: str,
    *,
    limit: int = 10,
    allow_synthesis: bool = True,
) -> list[str]:
    """The full next-page plan for a listing page: linked pages, then synthesised.

    Sites commonly render only a window of page links ("1 2 3 ... 50"), so once
    a pattern is proven we extend it to fill the remaining budget. When a
    "Last" link declared the true page count, extension means filling the gap
    *between* the window and that last page - never inventing pages past the
    end the site itself stated.
    """
    linked, known_last = _discover(page, base_url, limit=limit, same_domain_only=True)
    if len(linked) >= limit or not allow_synthesis:
        return linked[:limit]

    # Prove the pattern from whatever we found, falling back to the base URL
    # when it is itself paginated.
    template = next((url for url in linked if is_paginated(url)), "")
    if not template and is_paginated(base_url):
        template = base_url
    if not template:
        return linked

    offset_step = _infer_offset_step([base_url, *linked]) if offset_of(template) else None
    current = page_number_of(base_url) or 1

    if known_last is not None:
        # "1 2 3 ... 50": the linked window plus a last page. The missing
        # listings live on pages 4..49, so those are what get synthesised.
        have = {page_number_of(url) for url in linked}
        have.add(current)
        extra: list[str] = []
        for number in range(current + 1, known_last + 1):
            if len(extra) >= limit - len(linked):
                break
            if number in have:
                continue
            url = with_page(template, number, offset_step=offset_step)
            if url:
                extra.append(url)
    else:
        highest = max(
            [page_number_of(url) or 0 for url in linked] + [page_number_of(template) or 0]
        )
        if offset_step:
            # An offset URL carries no page number, so the highest observed
            # offset is what marks how far the links already reach.
            offsets = [found[1] for url in [base_url, *linked] if (found := offset_of(url))]
            highest = max(highest, max(offsets) // offset_step + 1)
        extra = synthesize_pagination(
            template, start=highest + 1, count=limit - len(linked),
            offset_step=offset_step,
        )

    seen = {url.rstrip("/").lower() for url in linked}
    seen.add(base_url.rstrip("/").lower())
    for url in extra:
        key = url.rstrip("/").lower()
        if key not in seen:
            seen.add(key)
            linked.append(url)
    return linked[:limit]


__all__ = [
    "discover_pagination",
    "is_paginated",
    "offset_of",
    "page_number_of",
    "paginate",
    "synthesize_pagination",
    "with_page",
]
