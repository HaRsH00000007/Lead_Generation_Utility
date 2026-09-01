"""Parse a raw search phrase into a StructuredIntent.

Input is whatever the user typed, or the ``q`` parameter lifted out of a search
URL. Output is the structured description the discovery engine plans against.

Nothing is invented: a field stays empty when the query does not state it.
"""

from __future__ import annotations

import re

from ..scraper.source_analyzer import INDUSTRY_MAP, MAJOR_CITIES, STOPWORDS, US_STATES
from .models import StructuredIntent

# Nouns naming the kind of business. Longest first so "law firm" beats "firm".
BUSINESS_TYPES: tuple[str, ...] = (
    "law firms", "law firm", "law offices", "law office", "law practice",
    "legal practices", "legal practice", "legal services",
    "attorneys", "attorney", "lawyers", "lawyer", "solicitors", "solicitor",
    "barristers", "barrister", "advocates", "advocate", "paralegals",
    "lpo firms", "lpo companies", "lpo", "legal process outsourcing",
    "accounting firms", "accounting firm", "accountants", "accountant",
    "cpa firms", "cpa firm", "cpas", "cpa", "bookkeepers", "bookkeeper",
    "outsourced accounting firms", "outsourced accounting", "bookkeeping firms",
    "tax preparers", "tax advisors", "tax firms", "virtual accounting firms",
    "marketing agencies", "marketing agency", "advertising agencies",
    "advertising agency", "digital agencies", "digital agency",
    "seo agencies", "seo agency", "pr firms", "pr firm", "design studios",
    "design studio", "creative agencies", "creative agency",
    "software companies", "software company", "software development companies",
    "it companies", "it services companies", "it consultants",
    "web development companies", "web design companies", "app developers",
    "managed service providers", "tech companies",
    "consulting firms", "consulting firm", "consultants", "consultancies",
    "consultancy", "advisory firms",
    "medical practices", "medical practice", "clinics", "clinic",
    "hospitals", "hospital", "doctors", "doctor", "physicians", "physician",
    "dentists", "dentist", "dental practices", "dental practice",
    "orthodontists", "chiropractors", "chiropractor", "therapists",
    "therapist", "psychologists", "psychiatrists", "veterinarians",
    "dermatologists", "surgeons", "optometrists", "pediatricians",
    "real estate agencies", "real estate agency", "real estate agents",
    "realtors", "realtor", "brokerages", "brokerage", "brokers", "broker",
    "property managers", "property management companies",
    "mortgage brokers", "mortgage lenders",
    "construction companies", "construction company", "contractors",
    "contractor", "builders", "builder", "roofers", "roofing companies",
    "plumbers", "plumber", "electricians", "electrician", "hvac companies",
    "hvac contractors", "landscapers", "landscaping companies",
    "remodelers", "remodeling companies", "painters", "flooring companies",
    "insurance agencies", "insurance agency", "insurance brokers",
    "financial advisors", "financial advisers", "financial planners",
    "wealth managers", "investment firms", "investment advisors",
    "banks", "bank", "credit unions", "lenders",
    "rpo companies", "rpo agencies", "rpo agency", "rpo providers", "rpo provider",
    "rpo firms", "rpo firm", "rpo", "recruitment process outsourcing firms",
    "recruitment process outsourcing companies", "recruitment process outsourcing",
    "recruitment agencies", "recruiting firms", "staffing agencies",
    "staffing firms", "headhunters", "employment agencies", "talent acquisition firms",
    "talent acquisition companies", "executive search firms", "executive search agencies",
    "bpo companies", "bpo agencies", "bpo firms", "bpo", "business process outsourcing",
    "restaurants", "restaurant", "cafes", "cafe", "caterers",
    "catering companies", "hotels", "hotel", "breweries", "brewery",
    "salons", "salon", "spas", "spa", "barbershops", "barbers",
    "gyms", "gym", "fitness studios", "personal trainers", "yoga studios",
    "manufacturers", "manufacturer", "manufacturing companies",
    "suppliers", "supplier", "distributors", "distributor", "wholesalers",
    "logistics companies", "freight companies", "trucking companies",
    "moving companies", "movers", "couriers", "shipping companies",
    "auto dealers", "car dealerships", "dealerships", "mechanics",
    "auto repair shops", "body shops",
    "schools", "school", "universities", "colleges", "training providers",
    "tutoring companies", "academies", "academy",
    "nonprofits", "nonprofit", "charities", "charity", "associations",
    "association", "foundations", "foundation",
    "agencies", "agency", "firms", "firm", "companies", "company",
    "businesses", "business", "practices", "practice", "providers",
    "provider", "services", "specialists", "specialist", "experts",
)

# Service / speciality qualifiers that sit in front of the business type.
SERVICE_TERMS: tuple[str, ...] = (
    "rpo", "recruitment process outsourcing", "bpo", "lpo", "outsourced accounting",
    "talent acquisition", "executive search", "offshore", "outsourced",
    "immigration", "personal injury", "criminal defense", "criminal defence",
    "family", "divorce", "estate planning", "probate", "bankruptcy",
    "employment", "labor", "labour", "corporate", "intellectual property",
    "patent", "trademark", "real estate", "tax", "workers compensation",
    "medical malpractice", "civil rights", "class action", "litigation",
    "business", "commercial", "environmental", "securities", "antitrust",
    "elder", "disability", "social security", "veterans", "dui", "dwi",
    "cosmetic", "pediatric", "orthopedic", "cardiology", "dermatology",
    "residential", "commercial", "industrial", "luxury",
    "digital", "content", "social media", "email", "performance", "brand",
    "cloud", "cybersecurity", "data", "ai", "machine learning", "mobile",
    "b2b", "b2c", "ecommerce", "saas", "enterprise", "small business",
)

# Note: "new" is deliberately NOT a modifier. Stripping it would destroy
# "New York", "New Jersey", "New Orleans" and "New Hampshire".
MODIFIERS: tuple[str, ...] = (
    "best", "top rated", "top-rated", "top", "leading", "cheap", "affordable",
    "near me", "nearby", "local", "trusted", "recommended", "reviews",
    "list of", "directory of", "24 hour", "emergency", "free",
    "largest", "biggest", "boutique", "independent",
)

COUNTRY_TERMS: dict[str, str] = {
    "usa": "US", "u.s.a": "US", "u.s.": "US", "united states": "US",
    "america": "US", "us": "US",
    "uk": "GB", "united kingdom": "GB", "england": "GB", "scotland": "GB",
    "wales": "GB", "britain": "GB", "great britain": "GB",
    "canada": "CA", "australia": "AU", "new zealand": "NZ",
    "ireland": "IE", "india": "IN", "singapore": "SG", "germany": "DE",
    "france": "FR", "spain": "ES", "italy": "IT", "netherlands": "NL",
    "uae": "AE", "united arab emirates": "AE", "south africa": "ZA",
}

# Cities whose common shorthand needs expanding before matching.
CITY_ALIASES: dict[str, str] = {
    "nyc": "new york city", "ny city": "new york city",
    "la": "los angeles", "l.a.": "los angeles",
    "sf": "san francisco", "sfo": "san francisco",
    "dc": "washington", "d.c.": "washington", "washington dc": "washington",
    "philly": "philadelphia", "vegas": "las vegas", "nola": "new orleans",
    "atl": "atlanta", "chi": "chicago", "bos": "boston",
}

# Non-US cities whose country is unambiguous. Without this, "marketing
# agencies in London" leaves country blank and a US-only source is not gated
# out of the discovery plan.
# Deliberately excludes Birmingham, Manchester and Bristol: each names a real
# US city too, and guessing wrong is worse than leaving the country unset.
NON_US_CITY_COUNTRIES: dict[str, str] = {
    "london": "GB", "leeds": "GB",
    "glasgow": "GB", "edinburgh": "GB", "liverpool": "GB",
    "toronto": "CA", "vancouver": "CA", "montreal": "CA", "calgary": "CA",
    "ottawa": "CA",
    "sydney": "AU", "melbourne": "AU", "brisbane": "AU", "perth": "AU",
    "auckland": "NZ", "dublin": "IE", "singapore": "SG",
    "hong kong": "HK", "dubai": "AE",
    "mumbai": "IN", "delhi": "IN", "bangalore": "IN", "chennai": "IN",
    "hyderabad": "IN", "pune": "IN", "kolkata": "IN",
}

_EXTRA_US_CITIES = (
    "new york city", "salt lake city", "kansas city", "oklahoma city",
    "jersey city", "long island", "silicon valley",
)

# The US portion of MAJOR_CITIES ends where the international ones begin.
_US_CITY_SET = frozenset(
    {*MAJOR_CITIES[: MAJOR_CITIES.index("london")], *_EXTRA_US_CITIES}
    if "london" in MAJOR_CITIES
    else {*MAJOR_CITIES, *_EXTRA_US_CITIES}
)

# Multi-word city names must be tried before their single-word prefixes so
# "New York City" is not truncated to "New York".
_CITY_CANDIDATES = tuple(
    sorted({*MAJOR_CITIES, *_EXTRA_US_CITIES}, key=len, reverse=True)
)

# State codes that double as capitalised English words. Uppercase alone is not
# enough to trust these - only a leading comma ("Nashville, IN") is.
_AMBIGUOUS_STATE_TOKENS = frozenset({"IN", "OR", "ME", "OK", "HI", "OH"})


def parse_query(query: str) -> StructuredIntent:
    """Turn a raw search phrase into a StructuredIntent."""
    intent = StructuredIntent(raw_query=(query or "").strip())
    if not intent.raw_query:
        return intent

    working = _normalize(intent.raw_query)

    # --- modifiers (removed before the rest, they are never the business) ---
    for modifier in MODIFIERS:
        if re.search(rf"\b{re.escape(modifier)}\b", working):
            intent.modifiers.append(modifier)
            working = re.sub(rf"\b{re.escape(modifier)}\b", " ", working)
    working = re.sub(r"\s+", " ", working).strip()

    # --- location ----------------------------------------------------------
    city, state, country, working = _extract_location(working, intent.raw_query)
    intent.city, intent.state, intent.country = city, state, country
    if city or state:
        intent.location = ", ".join(p for p in (_title(city), state) if p)
        intent.confidence += 35
    elif country:
        intent.location = country
        intent.confidence += 10

    # --- business type -----------------------------------------------------
    for candidate in sorted(BUSINESS_TYPES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(candidate)}\b", working):
            intent.business_type = candidate
            intent.confidence += 25
            break

    # --- service / speciality ---------------------------------------------
    for term in sorted(SERVICE_TERMS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(term)}\b", working):
            # "business" is only a service qualifier when something follows it.
            if term in ("business", "commercial") and not intent.business_type:
                continue
            intent.service = term
            intent.confidence += 15
            break

    # --- industry ----------------------------------------------------------
    haystack = f"{intent.raw_query.lower()} {intent.business_type} {intent.service}"
    best_industry, best_hits = "", 0
    for industry, terms in INDUSTRY_MAP.items():
        hits = sum(1 for term in terms if term in haystack)
        if hits > best_hits:
            best_industry, best_hits = industry, hits
    if best_hits:
        intent.industry = best_industry
        intent.confidence += min(25, 10 * best_hits)

    # --- keywords ----------------------------------------------------------
    intent.keywords = _keywords(intent.raw_query)
    if intent.keywords:
        intent.confidence += 10

    intent.confidence = max(0, min(100, intent.confidence))
    return intent


def _normalize(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"[\"'`]", " ", value)
    value = re.sub(r"[^\w\s\-.&]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    # Expand shorthand before any matching happens.
    for alias, full in CITY_ALIASES.items():
        value = re.sub(rf"\b{re.escape(alias)}\b", full, value)
    return value


def _extract_location(text: str, raw: str = "") -> tuple[str, str, str, str]:
    """(city, state, country, remaining_text).

    ``raw`` is the untouched query, used for case-sensitive state-abbreviation
    matching. Without it, the preposition "in" reads as Indiana.
    """
    city = state = country = ""
    remaining = text

    for name, abbrev in COUNTRY_TERMS.items():
        if re.search(rf"\b{re.escape(name)}\b", remaining):
            # "us" is too short to trust unless it stands alone as a country.
            if name in ("us", "u.s.") and not re.search(r"\bin (?:the )?us\b", remaining):
                continue
            country = abbrev
            remaining = re.sub(rf"\b{re.escape(name)}\b", " ", remaining)
            break

    for candidate in _CITY_CANDIDATES:
        if re.search(rf"\b{re.escape(candidate)}\b", remaining):
            city = candidate
            remaining = re.sub(rf"\b{re.escape(candidate)}\b", " ", remaining)
            break

    for name, abbrev in US_STATES.items():
        if re.search(rf"\b{re.escape(name)}\b", remaining):
            state = abbrev
            remaining = re.sub(rf"\b{re.escape(name)}\b", " ", remaining)
            break
    if not state and raw:
        # A two-letter abbreviation only counts when the user actually wrote it
        # in capitals ("Chicago, IL"). Lower-case "in", "at", "or", "me" are
        # English words that collide with IN, AT, OR and ME - and an all-caps
        # query capitalises those words too, so "SOFTWARE COMPANIES IN AUSTIN"
        # proves nothing about Indiana. Only a comma keeps the claim alive
        # ("Nashville, IN" is unambiguous whatever the casing).
        abbrevs = set(US_STATES.values())
        raw_is_all_caps = raw == raw.upper()
        for match in re.finditer(r"(,\s*|\s)([A-Z]{2})\b", raw):
            token = match.group(2)
            if token not in abbrevs:
                continue
            comma_preceded = match.group(1).startswith(",")
            if not comma_preceded:
                if raw_is_all_caps:
                    continue
                if token in _AMBIGUOUS_STATE_TOKENS:
                    continue
            state = token
            remaining = re.sub(rf"\b{token.lower()}\b", " ", remaining, count=1)
            break

    # "in <place>" that we do not recognise is still a location.
    if not city and not state:
        match = re.search(r"\b(?:in|near|around|serving)\s+([a-z][a-z\s\-]{2,40})$", remaining)
        if match:
            candidate = match.group(1).strip()
            tokens = [t for t in candidate.split() if t not in STOPWORDS]
            if tokens:
                city = " ".join(tokens)
                remaining = remaining[: match.start()]

    if country == "" and (city or state):
        # A US state or a recognised US city implies the US. Anything we do not
        # recognise leaves country blank rather than guessing.
        if state or city in _US_CITY_SET:
            country = "US"
        elif city in NON_US_CITY_COUNTRIES:
            # Only when no US state was found - "Birmingham, AL" must stay US.
            country = NON_US_CITY_COUNTRIES[city]

    remaining = re.sub(r"\b(in|near|around|serving|at)\b", " ", remaining)
    return city, state, country, re.sub(r"\s+", " ", remaining).strip()


def _keywords(text: str, limit: int = 10) -> list[str]:
    text = re.sub(r"[^\w\s\-]", " ", (text or "").lower())
    out: list[str] = []
    for token in text.split():
        if len(token) < 3 or token in STOPWORDS or token.isdigit():
            continue
        if token not in out:
            out.append(token)
        if len(out) >= limit:
            break
    return out


def _title(value: str) -> str:
    return " ".join(w.capitalize() for w in (value or "").split())
