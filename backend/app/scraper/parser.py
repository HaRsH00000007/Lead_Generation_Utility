"""HTML parsing helpers on top of selectolax.

This module knows nothing about leads. It turns raw HTML into structures the
extractors can reason over: clean text, metadata, JSON-LD, microdata, links,
and "cards" (DOM containers that look like one person/business each).
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Iterable, Iterator

from selectolax.parser import HTMLParser, Node

logger = logging.getLogger(__name__)

# Elements whose text is never content.
NOISE_TAGS = ("script", "style", "noscript", "svg", "canvas", "template", "iframe")

# Containers that usually wrap exactly one person or business entry.
CARD_SELECTORS = (
    "[itemtype*='Person']",
    "[itemtype*='LocalBusiness']",
    "[itemtype*='Organization']",
    "article",
    ".card", ".team-member", ".team_member", ".teammember", ".member",
    ".staff", ".staff-member", ".person", ".people-item", ".profile",
    ".bio", ".attorney", ".attorney-card", ".lawyer", ".professional",
    ".employee", ".directory-item", ".listing", ".listing-item",
    ".result", ".search-result", ".business", ".vcard", ".contact-card",
    ".agent", ".agent-card", ".doctor", ".provider", ".advisor",
    "li.person", "li.member", "li.result", ".entry", ".item",
    "[class*='team-'], [class*='staff-'], [class*='member-']",
)

BLOCK_TAGS = {
    "div", "section", "article", "li", "td", "tr", "p", "figure", "aside",
    "header", "footer", "main", "nav", "dd", "dl", "dt", "blockquote",
}


@dataclass(slots=True)
class PageMeta:
    title: str = ""
    description: str = ""
    h1: list[str] = field(default_factory=list)
    h2: list[str] = field(default_factory=list)
    canonical: str = ""
    og_site_name: str = ""
    og_title: str = ""
    og_type: str = ""
    lang: str = ""
    generator: str = ""


@dataclass(slots=True)
class RawLink:
    href: str
    anchor_text: str
    title_attr: str = ""
    rel: str = ""
    context: str = ""       # nearby text, for relevance scoring
    in_nav: bool = False
    in_footer: bool = False


class ParsedPage:
    """A parsed HTML document with cached derived views."""

    __slots__ = ("url", "html", "tree", "_text", "_meta", "_jsonld", "_body_html")

    def __init__(self, html: str, url: str = ""):
        self.url = url
        self.html = html or ""
        try:
            self.tree = HTMLParser(self.html)
        except Exception as exc:  # pragma: no cover - selectolax is tolerant
            logger.warning("HTML parse failed for %s: %s", url, exc)
            self.tree = HTMLParser("<html></html>")
        self._text: str | None = None
        self._meta: PageMeta | None = None
        self._jsonld: list[dict] | None = None
        self._body_html: str | None = None

    # -- text --------------------------------------------------------------
    @property
    def text(self) -> str:
        """Visible text with noise stripped and whitespace collapsed."""
        if self._text is None:
            self._text = extract_text(self.tree)
        return self._text

    @property
    def body_html(self) -> str:
        """HTML with script/style removed - safe to regex over."""
        if self._body_html is None:
            self._body_html = re.sub(
                r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", self.html
            )
        return self._body_html

    # -- metadata ----------------------------------------------------------
    @property
    def meta(self) -> PageMeta:
        if self._meta is None:
            self._meta = extract_meta(self.tree)
        return self._meta

    @property
    def json_ld(self) -> list[dict]:
        if self._jsonld is None:
            self._jsonld = extract_json_ld(self.tree)
        return self._jsonld

    # -- queries -----------------------------------------------------------
    def css(self, selector: str) -> list[Node]:
        try:
            return self.tree.css(selector)
        except Exception:
            return []

    def css_first(self, selector: str) -> Node | None:
        try:
            return self.tree.css_first(selector)
        except Exception:
            return None

    def links(self) -> list[RawLink]:
        return extract_links(self.tree)

    def cards(self) -> list[Node]:
        return find_cards(self.tree)


# ---------------------------------------------------------------------------
# extraction primitives
# ---------------------------------------------------------------------------

def parse(html: str, url: str = "") -> ParsedPage:
    return ParsedPage(html, url)


def _strip_noise(tree: HTMLParser) -> None:
    for tag in NOISE_TAGS:
        for node in tree.css(tag):
            try:
                node.decompose()
            except Exception:
                pass


def extract_text(tree: HTMLParser) -> str:
    """Visible text. Mutates a copy, never the caller's tree."""
    try:
        clone = HTMLParser(tree.html or "")
    except Exception:
        return ""
    _strip_noise(clone)
    body = clone.body or clone.root
    if body is None:
        return ""
    raw = body.text(separator=" ", strip=False) or ""
    return collapse_whitespace(raw)


def collapse_whitespace(value: str) -> str:
    if not value:
        return ""
    value = html_lib.unescape(value)
    value = value.replace("\xa0", " ").replace("​", "")
    return re.sub(r"\s+", " ", value).strip()


def node_text(node: Node | None, limit: int | None = None) -> str:
    if node is None:
        return ""
    try:
        raw = node.text(separator=" ", strip=False) or ""
    except Exception:
        return ""
    text = collapse_whitespace(raw)
    if limit is not None and len(text) > limit:
        # Cut on a word boundary. Truncating mid-word produces fragments like
        # "Summary Block Thi" that downstream name detection would believe.
        text = text[:limit]
        if " " in text:
            text = text.rsplit(" ", 1)[0]
    return text


def extract_meta(tree: HTMLParser) -> PageMeta:
    meta = PageMeta()
    title_node = tree.css_first("title")
    meta.title = node_text(title_node, 400)

    for node in tree.css("meta"):
        attrs = node.attributes
        name = (attrs.get("name") or attrs.get("property") or attrs.get("itemprop") or "").lower()
        content = collapse_whitespace(attrs.get("content") or "")
        if not name or not content:
            continue
        if name in ("description", "og:description", "twitter:description") and not meta.description:
            meta.description = content[:1000]
        elif name == "og:site_name":
            meta.og_site_name = content[:200]
        elif name == "og:title":
            meta.og_title = content[:400]
        elif name == "og:type":
            meta.og_type = content[:100]
        elif name == "generator":
            meta.generator = content[:200]

    canonical = tree.css_first("link[rel='canonical']")
    if canonical is not None:
        meta.canonical = (canonical.attributes.get("href") or "").strip()

    html_node = tree.css_first("html")
    if html_node is not None:
        meta.lang = (html_node.attributes.get("lang") or "").strip()[:20]

    meta.h1 = [t for t in (node_text(n, 300) for n in tree.css("h1")) if t][:10]
    meta.h2 = [t for t in (node_text(n, 300) for n in tree.css("h2")) if t][:30]
    return meta


def extract_json_ld(tree: HTMLParser) -> list[dict]:
    """All JSON-LD objects, flattened out of @graph and arrays."""
    out: list[dict] = []
    for node in tree.css("script[type='application/ld+json']"):
        raw = node.text(strip=True) or ""
        if not raw:
            continue
        raw = raw.strip()
        # Some CMSs emit HTML comments or trailing commas around the JSON.
        raw = re.sub(r"^<!--|-->$", "", raw).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            except Exception:
                continue
        out.extend(_flatten_json_ld(data))
    return out[:200]


def _flatten_json_ld(data, depth: int = 0) -> Iterator[dict]:
    if depth > 6:
        return
    if isinstance(data, list):
        for item in data:
            yield from _flatten_json_ld(item, depth + 1)
    elif isinstance(data, dict):
        if "@graph" in data:
            yield from _flatten_json_ld(data.get("@graph"), depth + 1)
        yield data
        for key in ("employee", "employees", "member", "members", "founder",
                    "founders", "author", "publisher", "parentOrganization",
                    "subOrganization", "itemListElement", "item", "about",
                    "mainEntity", "contactPoint", "address", "location"):
            if key in data:
                yield from _flatten_json_ld(data.get(key), depth + 1)


def extract_microdata(tree: HTMLParser) -> list[dict]:
    """Lightweight microdata scrape: one dict per itemscope element."""
    items: list[dict] = []
    for scope in tree.css("[itemscope]"):
        itemtype = (scope.attributes.get("itemtype") or "").strip()
        props: dict[str, str] = {}
        for prop_node in scope.css("[itemprop]"):
            name = (prop_node.attributes.get("itemprop") or "").strip()
            if not name:
                continue
            value = (
                prop_node.attributes.get("content")
                or prop_node.attributes.get("href")
                or prop_node.attributes.get("src")
                or node_text(prop_node, 300)
            )
            value = collapse_whitespace(str(value or ""))
            if value and name not in props:
                props[name] = value
        if props:
            items.append({"@type": itemtype, **props})
    return items[:200]


def extract_links(tree: HTMLParser) -> list[RawLink]:
    """Every <a href>, with anchor text and surrounding context."""
    links: list[RawLink] = []
    for node in tree.css("a"):
        attrs = node.attributes
        href = (attrs.get("href") or "").strip()
        if not href:
            continue
        anchor = node_text(node, 300)
        if not anchor:
            # Image links: fall back to alt/title/aria-label.
            img = node.css_first("img")
            if img is not None:
                anchor = collapse_whitespace(img.attributes.get("alt") or "")
            if not anchor:
                anchor = collapse_whitespace(attrs.get("aria-label") or "")
        links.append(
            RawLink(
                href=href,
                anchor_text=anchor[:300],
                title_attr=collapse_whitespace(attrs.get("title") or "")[:200],
                rel=(attrs.get("rel") or "").lower(),
                context=_link_context(node),
                in_nav=_within(node, ("nav", "header")),
                in_footer=_within(node, ("footer",)),
            )
        )
    return links


def _link_context(node: Node, limit: int = 300) -> str:
    """Text of the nearest meaningful ancestor - used for relevance scoring."""
    parent = node.parent
    hops = 0
    while parent is not None and hops < 3:
        if parent.tag in BLOCK_TAGS:
            text = node_text(parent, limit * 3)
            if len(text) > 20:
                return text[:limit]
        parent = parent.parent
        hops += 1
    return ""


def _within(node: Node, tags: Iterable[str]) -> bool:
    parent = node.parent
    hops = 0
    tagset = set(tags)
    while parent is not None and hops < 12:
        if parent.tag in tagset:
            return True
        cls = (parent.attributes.get("class") or "").lower()
        pid = (parent.attributes.get("id") or "").lower()
        if any(t in cls or t in pid for t in tagset):
            return True
        parent = parent.parent
        hops += 1
    return False


def find_cards(tree: HTMLParser) -> list[Node]:
    """DOM containers that plausibly hold one person or business each.

    De-duplicated and de-nested: when a card contains another card we keep the
    inner one, because that is the tighter association boundary.
    """
    found: list[Node] = []
    seen: set[int] = set()
    for selector in CARD_SELECTORS:
        for node in _safe_css(tree, selector):
            key = id(node)
            if key in seen:
                continue
            seen.add(key)
            found.append(node)

    if not found:
        return []

    # Drop any card that strictly contains another card.
    inner_ids = set()
    for node in found:
        for other in found:
            if other is node:
                continue
            if _is_ancestor(node, other):
                inner_ids.add(id(node))
                break

    cards = [n for n in found if id(n) not in inner_ids]
    # A card with an enormous amount of text is really a page section.
    cards = [n for n in cards if len(node_text(n, 6000)) <= 3000]
    return cards[:500]


def _safe_css(tree: HTMLParser, selector: str) -> list[Node]:
    try:
        return tree.css(selector)
    except Exception:
        return []


def _is_ancestor(candidate: Node, descendant: Node, max_depth: int = 20) -> bool:
    parent = descendant.parent
    depth = 0
    while parent is not None and depth < max_depth:
        if parent is candidate:
            return True
        parent = parent.parent
        depth += 1
    return False


def nearest_container(node: Node, levels: int = 4) -> Node:
    """Walk up to the closest block-level ancestor with real content."""
    current = node
    parent = node.parent
    hops = 0
    while parent is not None and hops < levels:
        current = parent
        if parent.tag in BLOCK_TAGS and len(node_text(parent, 2000)) > 40:
            return parent
        parent = parent.parent
        hops += 1
    return current


def ancestors(node: Node, levels: int = 6) -> Iterator[Node]:
    parent = node.parent
    hops = 0
    while parent is not None and hops < levels:
        yield parent
        parent = parent.parent
        hops += 1


def attribute_values(tree: HTMLParser) -> Iterator[str]:
    """Every attribute value on the page - emails hide in data-* attributes."""
    root = tree.root
    if root is None:
        return
    for node in root.traverse(include_text=False):
        try:
            for value in node.attributes.values():
                if value:
                    yield value
        except Exception:
            continue
