"""Scraper for directory pages: many businesses, one card each.

Reads a listing three ways and merges the results, because directories differ
wildly in how much they mark up:

1. **JSON-LD / structured data** - when a site publishes ``LocalBusiness`` or
   an ``ItemList``, it is telling us the name, website and address directly.
   This is the highest-quality signal available and is tried first.
2. **Repeated DOM cards** - the common case. Each card yields one business.
3. **Outbound-link fallback** - a plain ranking article ("The 20 best firms
   in...") has no cards at all, only links. Better a coarse candidate than
   nothing.
"""

from __future__ import annotations

import re

from ..discovery.models import BusinessCandidate, ScraperType
from ..discovery.url_classifier import UrlKind, classify_url
from ..scraper.links import (
    build_candidates,
    domain_of,
    group_by_domain,
    is_company_candidate,
    normalize_url,
)
from ..scraper.parser import ParsedPage, collapse_whitespace, node_text
from ..scraper.validators import registrable_domain
from .base import BaseScraper

# schema.org types that describe a business we could crawl.
_BUSINESS_TYPES = (
    "localbusiness", "organization", "corporation", "professionalservice",
    "legalservice", "attorney", "medicalbusiness", "medicalorganization",
    "dentist", "physician", "accountingservice", "financialservice",
    "realestateagent", "homeandconstructionbusiness", "generalcontractor",
    "store", "restaurant", "hotel", "educationalorganization", "ngo",
)


class DirectoryScraper(BaseScraper):
    """Extract every business listed on a directory page."""

    scraper_type = ScraperType.DIRECTORY

    def parse_listing(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        found: dict[str, BusinessCandidate] = {}

        for candidate in self._from_structured_data(page, url):
            self._merge(found, candidate)

        for candidate in self._from_cards(page, url):
            self._merge(found, candidate)

        # Internal profile links. Many directories list each business as a link
        # to its own profile page on the directory and never expose the
        # company's website on the listing at all - Chambers Associate lists
        # ~60 firms this way and shows two external domains. Without this pass
        # those businesses are invisible.
        #
        # A card that already carried this profile URL has the richer record
        # (it usually also has the website, phone and address), so those
        # profile links are skipped rather than merged - they key on the URL
        # instead of the domain and would otherwise duplicate the business.
        claimed = {
            business.profile_url.rstrip("/").lower()
            for business in found.values() if business.profile_url
        }
        for candidate in self._from_profile_links(page, url, claimed=claimed):
            self._merge(found, candidate)

        if not found:
            for candidate in self._from_links(page, url):
                self._merge(found, candidate)

        return list(found.values())

    # -- 1. structured data ------------------------------------------------
    def _from_structured_data(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        out: list[BusinessCandidate] = []
        for block in page.json_ld:
            for entity in _business_entities(block):
                candidate = self._candidate_from_entity(entity, url)
                if candidate is not None:
                    out.append(candidate)
        return out

    def _candidate_from_entity(self, entity: dict, url: str) -> BusinessCandidate | None:
        name = collapse_whitespace(str(entity.get("name") or ""))[:200]
        website = _first_url(entity.get("url") or entity.get("sameAs"))
        if not name and not website:
            return None

        address = entity.get("address")
        street = city = state = postal = country = ""
        if isinstance(address, dict):
            street = collapse_whitespace(str(address.get("streetAddress") or ""))
            city = collapse_whitespace(str(address.get("addressLocality") or ""))
            state = collapse_whitespace(str(address.get("addressRegion") or ""))
            postal = collapse_whitespace(str(address.get("postalCode") or ""))
            country = collapse_whitespace(str(address.get("addressCountry") or ""))
        elif isinstance(address, str):
            street = collapse_whitespace(address)

        source_domain = registrable_domain(url)
        website_domain = registrable_domain(website) if website else ""
        # A directory listing that "links" to the directory is not a website.
        if website_domain and website_domain == source_domain:
            website, website_domain = "", ""

        candidate = self.make_candidate(
            company_name=name,
            website_url=website,
            domain=website_domain,
            phone=collapse_whitespace(str(entity.get("telephone") or ""))[:64],
            address=street[:200],
            city=city[:120],
            state=state[:120],
            country=country[:120],
            postal_code=postal[:32],
            category=collapse_whitespace(str(entity.get("@type") or ""))[:80],
            description=collapse_whitespace(str(entity.get("description") or ""))[:500],
            source_url=url,
        )
        self.score_candidate(candidate, f"{name} {street} {city}")
        candidate.relevance_reasons.append("json_ld")
        return candidate

    # -- 2. DOM cards ------------------------------------------------------
    def _from_cards(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        out: list[BusinessCandidate] = []
        for card in page.cards():
            text = collapse_whitespace(node_text(card, 1500))
            if len(text) < self.min_card_text:
                continue

            name = self.card_name(card, text)
            profile_url, website_url = self.card_links(card, url)
            if not name and not website_url and not profile_url:
                continue

            phone, address, postal = self.card_contact(text)
            candidate = self.make_candidate(
                company_name=name,
                profile_url=profile_url,
                website_url=website_url,
                domain=registrable_domain(website_url) if website_url else "",
                phone=phone,
                address=address,
                postal_code=postal,
                # Location comes only from what this listing published. Using
                # the searched city here stamped every candidate with "New York
                # City", so a firm in Prince Frederick, MD classified as
                # EXACT_CITY for a New York search.
                city="",
                state="",
                description=text[:300],
                source_url=url,
            )
            self.score_candidate(candidate, text)
            out.append(candidate)
        return out

    # -- 2b. internal profile links ----------------------------------------
    def _from_profile_links(
        self, page: ParsedPage, url: str, *, claimed: set[str] | None = None
    ) -> list[BusinessCandidate]:
        """Businesses linked only by their profile page on this directory.

        These candidates carry a ``profile_url`` and no domain; the
        :class:`ProfileResolver` turns them into company websites in a later
        stage. Deliberately no fetching happens here.
        """
        source_domain = registrable_domain(url)
        if not source_domain:
            return []

        out: list[BusinessCandidate] = []
        seen: set[str] = set(claimed or ())

        for raw in page.links():
            absolute = normalize_url(raw.href, url)
            if not absolute or domain_of(absolute) != source_domain:
                continue
            anchor = collapse_whitespace(raw.anchor_text)
            if classify_url(absolute, source_domain=source_domain, anchor_text=anchor) is not UrlKind.DIRECTORY_PROFILE:
                continue

            key = absolute.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)

            # Navigation chrome links to profiles too; a profile link with no
            # readable label is not worth a fetch.
            name = anchor[:200] if _plausible_company_label(anchor) else ""
            if not name and not _slug_looks_named(absolute):
                continue

            candidate = self.make_candidate(
                company_name=name,
                profile_url=absolute,
                description=collapse_whitespace(raw.context)[:300],
                source_url=url,
                # Location comes only from what this listing published. Using
                # the searched city here stamped every candidate with "New York
                # City", so a firm in Prince Frederick, MD classified as
                # EXACT_CITY for a New York search.
                city="",
                state="",
            )
            self.score_candidate(candidate, f"{anchor} {raw.context}")
            candidate.relevance_reasons.append("profile_link")
            out.append(candidate)

        return out

    # -- 3. outbound links -------------------------------------------------
    def _from_links(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        """Last resort for prose listicles with no repeated structure."""
        source_domain = domain_of(url)
        candidates = build_candidates(
            page.links(),
            url,
            intent_keywords=self.intent.keyword_tuple(),
            include_same_domain=False,
            include_external=True,
        )
        external = [
            c for c in candidates
            if is_company_candidate(c.url) and c.domain and c.domain != source_domain
        ]

        out: list[BusinessCandidate] = []
        for domain, group in group_by_domain(external).items():
            best = group[0]
            name = collapse_whitespace(best.anchor_text)[:200]
            candidate = self.make_candidate(
                company_name=name if len(name) > 2 else "",
                website_url=best.url,
                domain=domain,
                description=collapse_whitespace(best.context)[:300],
                source_url=url,
            )
            self.score_candidate(candidate, f"{best.anchor_text} {best.context}")
            candidate.relevance_reasons.append("link_fallback")
            out.append(candidate)
        return out

    # -- merging -----------------------------------------------------------
    @staticmethod
    def _merge(found: dict[str, BusinessCandidate], candidate: BusinessCandidate) -> None:
        """Keep one record per business, filling gaps from later sightings."""
        key = candidate.key()
        if not key:
            return
        existing = found.get(key)
        if existing is None:
            found[key] = candidate
            return
        for field_name in ("company_name", "profile_url", "website_url", "domain",
                           "phone", "address", "city", "state", "country",
                           "postal_code", "category", "description"):
            if not getattr(existing, field_name) and getattr(candidate, field_name):
                setattr(existing, field_name, getattr(candidate, field_name))
        if candidate.relevance > existing.relevance:
            existing.relevance = candidate.relevance
            existing.relevance_reasons = candidate.relevance_reasons


# ---------------------------------------------------------------------------
# structured-data helpers
# ---------------------------------------------------------------------------

def _business_entities(block, depth: int = 0):
    """Yield business-shaped dicts from a JSON-LD block, following ItemLists."""
    if depth > 6 or not isinstance(block, dict):
        return

    types = block.get("@type") or ""
    type_names = {t.lower() for t in (types if isinstance(types, list) else [types]) if isinstance(t, str)}

    if type_names & set(_BUSINESS_TYPES):
        yield block

    # ItemList / CollectionPage wrap the actual listings.
    for key in ("itemListElement", "hasPart", "mainEntity", "about", "member", "item"):
        value = block.get(key)
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if isinstance(entry, dict):
                # ListItem indirection: {"@type":"ListItem","item":{...}}
                inner = entry.get("item") if entry.get("@type") == "ListItem" else entry
                if isinstance(inner, dict):
                    yield from _business_entities(inner, depth + 1)


def _first_url(value) -> str:
    if isinstance(value, str):
        return value.strip()[:500] if value.strip().startswith(("http://", "https://")) else ""
    if isinstance(value, list):
        for item in value:
            found = _first_url(item)
            if found:
                return found
    if isinstance(value, dict):
        return _first_url(value.get("url") or value.get("@id"))
    return ""


__all__ = ["DirectoryScraper"]


# ---------------------------------------------------------------------------
# profile-link helpers
# ---------------------------------------------------------------------------

# Anchor text that is site navigation rather than a business name.
_CHROME_LABELS = frozenset({
    "", "home", "about", "about us", "contact", "contact us", "more",
    "read more", "learn more", "view", "view all", "see all", "next",
    "previous", "back", "search", "menu", "login", "sign in", "register",
    "privacy", "terms", "sitemap", "help", "faq", "news", "blog", "events",
    "guides", "extras", "resources", "undefined", "null",
})


def _plausible_company_label(text: str) -> bool:
    value = (text or "").strip()
    if len(value) < 2 or len(value) > 160:
        return False
    if value.lower() in _CHROME_LABELS:
        return False
    if not re.search(r"[A-Za-z]{2}", value):
        return False
    return len(value.split()) <= 12


def _slug_looks_named(url: str) -> bool:
    """A profile URL whose slug reads like a company name, e.g. /king-spalding/...

    Used when the anchor text is empty - an image link, or a card whose label
    sits outside the anchor - so the listing is not silently dropped.
    """
    from urllib.parse import urlsplit

    for segment in (urlsplit(url).path or "").strip("/").split("/"):
        if segment.isdigit() or len(segment) < 4:
            continue
        words = [w for w in segment.split("-") if w.isalpha() and len(w) > 2]
        if len(words) >= 2:
            return True
    return False
