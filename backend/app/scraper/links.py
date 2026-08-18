"""Link discovery, URL/domain normalisation and link prioritisation.

The crawl budget is finite, so the ordering produced here largely determines
how many real leads a run finds. Every candidate URL gets a 0-100 relevance
score built from its path, anchor text, surrounding context and whether it
matches the inferred search intent of the source page.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

from ..constants import (
    ABOUT_TOKENS,
    BINARY_EXTENSIONS,
    CONTACT_TOKENS,
    IRRELEVANT_PATH_TOKENS,
    LOCATION_TOKENS,
    NON_COMPANY_DOMAINS,
    PROFILE_TOKENS,
    SOCIAL_DOMAINS,
    TEAM_TOKENS,
    LinkType,
)
from .parser import RawLink
from .validators import registrable_domain, strip_www

# Tracking parameters that create duplicate URLs for identical content.
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_source_platform", "gclid", "fbclid", "msclkid", "dclid",
    "mc_cid", "mc_eid", "igshid", "ref", "referrer", "source", "_ga", "_gl",
    "yclid", "twclid", "s_kwcid", "campaignid", "adgroupid", "hsa_acc",
    "hsa_cam", "hsa_grp", "hsa_ad", "hsa_src", "hsa_tgt", "hsa_kw",
    "hsa_mt", "hsa_net", "hsa_ver", "vero_id", "wickedid", "sc_cid",
}

# Redirector params used by search engines and directories.
REDIRECT_PARAMS = ("url", "u", "q", "target", "redirect", "redirect_uri", "dest", "destination", "link", "goto", "out")

PAGINATION_RE = re.compile(
    r"(?:[?&](?:page|p|pg|start|offset|from)=\d+|/page/\d+|/p/\d+|/\d+/?$)", re.I
)


@dataclass(slots=True)
class Candidate:
    """A normalised, scored candidate URL."""

    url: str
    domain: str                      # registrable domain
    host: str                        # full host, www stripped
    anchor_text: str = ""
    context: str = ""
    source_url: str = ""
    link_type: LinkType = LinkType.UNKNOWN
    relevance: int = 0
    reasons: list[str] = field(default_factory=list)
    is_external: bool = False
    depth: int = 0

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "domain": self.domain,
            "anchor_text": self.anchor_text,
            "link_type": self.link_type.value,
            "relevance": self.relevance,
            "reasons": list(self.reasons),
            "source_url": self.source_url,
        }


# ---------------------------------------------------------------------------
# URL normalisation
# ---------------------------------------------------------------------------

def normalize_url(href: str, base_url: str = "") -> str:
    """Absolutise, strip tracking params and fragments. '' when unusable."""
    if not href:
        return ""
    href = href.strip()
    if not href or href.startswith("#"):
        return ""
    lowered = href.lower()
    if lowered.startswith(("javascript:", "mailto:", "tel:", "data:", "file:", "ftp:", "sms:", "callto:", "skype:", "whatsapp:")):
        return ""

    try:
        absolute = urljoin(base_url, href) if base_url else href
    except ValueError:
        return ""

    parts = urlsplit(absolute)
    if parts.scheme not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower().strip(".")
    if not host or "." not in host:
        return ""

    # Drop tracking params, keep meaningful query strings (pagination, ids).
    query = ""
    if parts.query:
        kept = []
        for key, values in parse_qs(parts.query, keep_blank_values=False).items():
            if key.lower() in TRACKING_PARAMS:
                continue
            for value in values:
                kept.append(f"{key}={value}")
        query = "&".join(sorted(kept))

    path = parts.path or "/"
    # Collapse duplicate slashes but keep a trailing slash distinction out of
    # the dedupe key by normalising it away (except for the root).
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    netloc = host
    if parts.port and parts.port not in (80, 443):
        netloc = f"{host}:{parts.port}"

    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


def unwrap_redirect(url: str) -> str:
    """Pull the real destination out of a redirector URL.

    Google result links look like /url?q=https://real.example.com/... - the
    destination is public information already present in the HTML, so reading
    it is plain parsing, not an anti-bot workaround.
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    params = parse_qs(parts.query)
    for key in REDIRECT_PARAMS:
        for candidate in params.get(key, []):
            candidate = unquote(candidate.strip())
            if candidate.startswith(("http://", "https://")):
                inner = urlsplit(candidate)
                if inner.hostname and "." in inner.hostname:
                    return candidate
    return url


def is_fetchable(url: str) -> bool:
    """False for assets, binaries and obviously useless endpoints."""
    if not url:
        return False
    parts = urlsplit(url)
    path = (parts.path or "").lower()
    if any(path.endswith(ext) for ext in BINARY_EXTENSIONS):
        return False
    if "/cdn-cgi/" in path or "/wp-json/" in path or path.endswith("/feed"):
        return False
    if len(url) > 2000:
        return False
    return True


def domain_of(url: str) -> str:
    return registrable_domain(url)


def host_of(url: str) -> str:
    return strip_www(urlsplit(url).hostname or "")


def is_social(url: str) -> str | None:
    """Return the lead field name when the URL is a known social profile."""
    domain = registrable_domain(url)
    return SOCIAL_DOMAINS.get(domain)


def is_company_candidate(url: str) -> bool:
    """Could this domain plausibly be a company's own website?"""
    domain = registrable_domain(url)
    if not domain or domain in NON_COMPANY_DOMAINS:
        return False
    if domain in SOCIAL_DOMAINS:
        return False
    tld = domain.rsplit(".", 1)[-1]
    if tld in ("gov", "mil"):
        return False
    return True


# ---------------------------------------------------------------------------
# Link classification and scoring
# ---------------------------------------------------------------------------

def _path_tokens(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path} {parts.query}".lower().replace("_", "-")


def classify_link(url: str, anchor_text: str = "", *, same_domain: bool = False) -> LinkType:
    path = _path_tokens(url)
    anchor = (anchor_text or "").lower().strip()
    haystack = f"{path} {anchor}"

    if is_social(url):
        return LinkType.SOCIAL
    if _has_token(haystack, CONTACT_TOKENS):
        return LinkType.CONTACT
    if _has_token(haystack, TEAM_TOKENS):
        return LinkType.TEAM
    if _has_token(haystack, ABOUT_TOKENS):
        return LinkType.ABOUT
    if _has_token(haystack, LOCATION_TOKENS):
        return LinkType.LOCATIONS
    if _has_token(path, PROFILE_TOKENS):
        return LinkType.PROFILE
    if _is_irrelevant(path):
        return LinkType.IRRELEVANT
    if PAGINATION_RE.search(url):
        return LinkType.PAGINATION
    if not same_domain and urlsplit(url).path.strip("/") == "":
        return LinkType.COMPANY_WEBSITE
    return LinkType.UNKNOWN


def _has_token(haystack: str, tokens: tuple[str, ...]) -> bool:
    for token in tokens:
        needle = token.replace("_", "-")
        if re.search(rf"(?:^|[/\-\s?&=]){re.escape(needle)}(?:$|[/\-\s?&=.])", haystack):
            return True
    return False


def _is_irrelevant(path: str) -> bool:
    return any(token in path for token in IRRELEVANT_PATH_TOKENS)


# Base weight per link type when crawling inside a company website.
TYPE_WEIGHTS = {
    LinkType.CONTACT: 45,
    LinkType.TEAM: 48,
    LinkType.PEOPLE: 46,
    LinkType.PROFILE: 38,
    LinkType.ABOUT: 30,
    LinkType.LOCATIONS: 22,
    LinkType.COMPANY_WEBSITE: 30,
    LinkType.LISTING: 20,
    LinkType.PAGINATION: 10,
    LinkType.UNKNOWN: 8,
    LinkType.SOCIAL: 0,
    LinkType.IRRELEVANT: -40,
}


def score_link(
    url: str,
    anchor_text: str = "",
    context: str = "",
    *,
    link_type: LinkType | None = None,
    same_domain: bool = False,
    intent_keywords: tuple[str, ...] = (),
    in_nav: bool = False,
    in_footer: bool = False,
    depth: int = 0,
) -> tuple[int, list[str]]:
    """Return (0-100 score, reasons)."""
    reasons: list[str] = []
    kind = link_type or classify_link(url, anchor_text, same_domain=same_domain)
    score = 30 + TYPE_WEIGHTS.get(kind, 8)
    if kind is not LinkType.UNKNOWN and TYPE_WEIGHTS.get(kind, 0) > 0:
        reasons.append(f"link_type_{kind.value.lower()}")

    parts = urlsplit(url)
    path = (parts.path or "/").lower()
    segments = [s for s in path.split("/") if s]

    # Shallow pages are more likely to be the real contact/team page.
    if len(segments) == 0:
        score += 6
        reasons.append("homepage")
    elif len(segments) <= 2:
        score += 4
    elif len(segments) >= 5:
        score -= 8
        reasons.append("deep_path")

    if _is_irrelevant(path):
        score -= 35
        reasons.append("irrelevant_path")

    # Anchor text signals.
    anchor = (anchor_text or "").lower()
    if anchor:
        if _has_token(anchor, CONTACT_TOKENS + TEAM_TOKENS):
            score += 12
            reasons.append("relevant_anchor_text")
        if any(w in anchor for w in ("visit website", "website", "official site", "view profile", "learn more about")):
            score += 8
            reasons.append("website_anchor")

    # Intent match against anchor + context + URL.
    if intent_keywords:
        haystack = f"{anchor} {context} {path}".lower()
        hits = sum(1 for kw in intent_keywords if kw and kw in haystack)
        if hits:
            score += min(18, 6 * hits)
            reasons.append("intent_match")

    if in_footer:
        score -= 4
    if in_nav and kind in (LinkType.CONTACT, LinkType.TEAM, LinkType.ABOUT):
        # Contact links genuinely live in the nav.
        score += 6
        reasons.append("primary_navigation")

    if kind is LinkType.SOCIAL:
        score = 0
        reasons.append("social_profile")

    score -= depth * 6
    if depth:
        reasons.append(f"depth_{depth}")

    if PAGINATION_RE.search(url) and kind is not LinkType.PAGINATION:
        score -= 5

    return max(0, min(100, score)), reasons


# ---------------------------------------------------------------------------
# Bulk discovery
# ---------------------------------------------------------------------------

def build_candidates(
    raw_links: list[RawLink],
    base_url: str,
    *,
    intent_keywords: tuple[str, ...] = (),
    depth: int = 0,
    include_same_domain: bool = True,
    include_external: bool = True,
) -> list[Candidate]:
    """Normalise, de-duplicate and score every link found on a page."""
    base_domain = domain_of(base_url)
    seen: dict[str, Candidate] = {}

    for raw in raw_links:
        url = normalize_url(raw.href, base_url)
        if not url:
            continue
        url = unwrap_redirect(url)
        url = normalize_url(url, base_url)
        if not url or not is_fetchable(url):
            continue

        domain = domain_of(url)
        if not domain:
            continue
        same_domain = domain == base_domain
        if same_domain and not include_same_domain:
            continue
        if not same_domain and not include_external:
            continue

        kind = classify_link(url, raw.anchor_text, same_domain=same_domain)
        score, reasons = score_link(
            url,
            raw.anchor_text,
            raw.context,
            link_type=kind,
            same_domain=same_domain,
            intent_keywords=intent_keywords,
            in_nav=raw.in_nav,
            in_footer=raw.in_footer,
            depth=depth,
        )

        existing = seen.get(url)
        if existing is not None:
            # Keep the strongest signal seen for this URL.
            if score > existing.relevance:
                existing.relevance = score
                existing.reasons = reasons
                existing.link_type = kind
            if not existing.anchor_text and raw.anchor_text:
                existing.anchor_text = raw.anchor_text
            continue

        seen[url] = Candidate(
            url=url,
            domain=domain,
            host=host_of(url),
            anchor_text=raw.anchor_text,
            context=raw.context[:300],
            source_url=base_url,
            link_type=kind,
            relevance=score,
            reasons=reasons,
            is_external=not same_domain,
            depth=depth,
        )

    return sorted(seen.values(), key=lambda c: (-c.relevance, len(c.url)))


def group_by_domain(candidates: list[Candidate]) -> dict[str, list[Candidate]]:
    grouped: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.domain, []).append(candidate)
    for urls in grouped.values():
        urls.sort(key=lambda c: -c.relevance)
    return grouped


def guess_priority_paths() -> tuple[tuple[str, int], ...]:
    """Well-known paths worth trying even when nothing links to them.

    Returned as (path, priority) with contact/team pages first.
    """
    return (
        ("/contact", 95), ("/contact-us", 94), ("/contactus", 88),
        ("/about", 78), ("/about-us", 77),
        ("/team", 92), ("/our-team", 91), ("/people", 88),
        ("/staff", 84), ("/leadership", 84), ("/attorneys", 88),
        ("/professionals", 86), ("/our-people", 85), ("/partners", 80),
        ("/locations", 70), ("/offices", 68),
    )
