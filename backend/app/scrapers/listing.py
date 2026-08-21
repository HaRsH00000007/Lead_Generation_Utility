"""Scraper for a single listing/profile page.

A directory's profile page describes one business in depth: its name, its own
website, a phone number, an address, sometimes the people who work there. The
website URL is the valuable part - it is what turns a directory entry into a
crawlable company domain.
"""

from __future__ import annotations

import re

from ..constants import NON_COMPANY_DOMAINS, SOCIAL_DOMAINS
from ..discovery.models import BusinessCandidate, ScraperType
from ..scraper.links import domain_of, is_company_candidate, normalize_url
from ..scraper.parser import ParsedPage, collapse_whitespace, node_text
from ..scraper.validators import registrable_domain
from .base import BaseScraper
from .directory import _business_entities, _first_url

# Anchor text on a profile page that points at the business's own site.
_WEBSITE_ANCHORS = (
    "website", "visit website", "view website", "official website", "web site",
    "homepage", "home page", "firm website", "company website", "visit site",
    "www", "go to website",
)


class ListingScraper(BaseScraper):
    """Read one business out of its profile page."""

    scraper_type = ScraperType.LISTING

    def should_paginate(self, page: ParsedPage, url: str) -> bool:
        # A profile page has no page 2.
        return False

    def parse_listing(self, page: ParsedPage, url: str) -> list[BusinessCandidate]:
        candidate = self.parse_profile(page, url)
        return [candidate] if candidate is not None else []

    def parse_profile(self, page: ParsedPage, url: str) -> BusinessCandidate | None:
        """The single business this page is about, or None if it names none."""
        structured = self._structured(page, url)

        name = structured.get("name") or self._name(page)
        website = structured.get("website") or self._website(page, url)
        website_domain = registrable_domain(website) if website else ""
        if website_domain and website_domain == registrable_domain(url):
            website, website_domain = "", ""

        if not name and not website:
            return None

        text = page.text[:4000]
        phone, address, postal = self.card_contact(text)

        candidate = self.make_candidate(
            company_name=name[:200],
            profile_url=url,
            website_url=website,
            domain=website_domain,
            phone=structured.get("phone") or phone,
            address=structured.get("address") or address,
            # Only what the profile page itself published - never the query.
            city=structured.get("city", ""),
            state=structured.get("state", ""),
            country=structured.get("country", ""),
            postal_code=structured.get("postal") or postal,
            description=(structured.get("description") or page.meta.description or text[:300])[:500],
            source_url=url,
        )
        self.score_candidate(candidate, text)
        return candidate

    # -- readers -----------------------------------------------------------
    def _structured(self, page: ParsedPage, url: str) -> dict[str, str]:
        """Fields published as JSON-LD, which beat anything scraped from text."""
        for block in page.json_ld:
            for entity in _business_entities(block):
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
                return {
                    "name": collapse_whitespace(str(entity.get("name") or ""))[:200],
                    "website": _first_url(entity.get("url") or entity.get("sameAs")),
                    "phone": collapse_whitespace(str(entity.get("telephone") or ""))[:64],
                    "address": street[:200],
                    "city": city[:120],
                    "state": state[:120],
                    "country": country[:120],
                    "postal": postal[:32],
                    "description": collapse_whitespace(str(entity.get("description") or ""))[:500],
                }
        return {}

    def _name(self, page: ParsedPage) -> str:
        for heading in page.meta.h1[:2]:
            value = collapse_whitespace(heading)
            if 2 < len(value) <= 160:
                return value
        # Titles are usually "Firm Name | Directory Name" - keep the first part.
        title = collapse_whitespace(page.meta.title)
        if title:
            first = re.split(r"\s+[|\-–—:]\s+", title)[0].strip()
            if 2 < len(first) <= 160:
                return first
        return ""

    def _website(self, page: ParsedPage, url: str) -> str:
        """The outbound link that is the business's own site."""
        source_domain = domain_of(url)
        best, best_score = "", -1

        for anchor in page.css("a"):
            href = anchor.attributes.get("href") or ""
            absolute = normalize_url(href, url)
            if not absolute:
                continue
            domain = domain_of(absolute)
            if not domain or domain == source_domain:
                continue
            if domain in SOCIAL_DOMAINS or domain in NON_COMPANY_DOMAINS:
                continue
            if not is_company_candidate(absolute):
                continue

            text = collapse_whitespace(node_text(anchor, 80)).lower()
            score = 40
            if any(token == text or token in text for token in _WEBSITE_ANCHORS):
                score += 40
            if text.startswith(("www.", "http")):
                score += 25
            if (absolute.split("//", 1)[-1].split("/", 1) + [""])[1] in ("", "/"):
                score += 15
            if score > best_score:
                best, best_score = absolute, score

        return best


__all__ = ["ListingScraper"]
