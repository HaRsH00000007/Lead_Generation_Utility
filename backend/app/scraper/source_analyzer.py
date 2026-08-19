"""Source page classification and search-intent inference.

The pasted URL is not always a Google page. We classify what kind of page it
is, then infer what the user was actually looking for so downstream stages can
prioritise relevant companies instead of every link on the page.

Intent is only ever *inferred* - if the page gives us nothing, ``search_intent``
stays empty rather than being invented.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from ..constants import SourceType
from .parser import ParsedPage, collapse_whitespace
from .validators import registrable_domain

SEARCH_ENGINE_DOMAINS = {
    "google.com", "google.co.uk", "google.ca", "google.com.au", "google.co.in",
    "google.de", "google.fr", "google.es", "google.it", "google.nl",
    "bing.com", "duckduckgo.com", "yahoo.com", "search.yahoo.com",
    "ecosia.org", "startpage.com", "brave.com", "mojeek.com", "baidu.com",
    "yandex.com", "search.marcia.com", "lite.duckduckgo.com",
}

# Query params that carry the user's search phrase.
QUERY_PARAMS = ("q", "query", "search", "s", "k", "keywords", "term", "text", "wd", "p", "search_query")

DIRECTORY_DOMAIN_HINTS = (
    "yelp.", "yellowpages.", "yell.com", "bbb.org", "manta.com", "thumbtack.",
    "angi.com", "angieslist.", "houzz.", "trustpilot.", "clutch.co",
    "avvo.com", "justia.com", "findlaw.com", "lawyers.com", "martindale.",
    "superlawyers.", "nolo.com", "healthgrades.", "zocdoc.", "vitals.com",
    "zillow.", "realtor.com", "chamberofcommerce.com", "dnb.com",
    "europages.", "kompass.com", "indiamart.", "justdial.", "tripadvisor.",
    "expertise.com", "goodfirms.co", "designrush.com", "upcity.com",
    "directory", "listing", "-association", "association.",
)

DIRECTORY_PATH_HINTS = (
    "/directory", "/listings", "/listing", "/members", "/member-directory",
    "/find-a", "/find-an", "/search", "/browse", "/category", "/categories",
    "/businesses", "/companies", "/firms", "/providers", "/professionals",
    "/results", "/biz/", "/topic/", "/best-", "/top-",
)

PROFESSIONAL_LISTING_HINTS = (
    "find a lawyer", "find an attorney", "find a doctor", "find a dentist",
    "find a professional", "find a member", "member directory",
    "our attorneys", "our lawyers", "our team", "our professionals",
    "meet our team", "meet the team", "our people", "our staff",
    "attorney directory", "physician directory", "provider directory",
)

INDUSTRY_MAP = {
    "legal": ("lawyer", "lawyers", "attorney", "attorneys", "law", "legal",
              "solicitor", "solicitors", "barrister", "counsel", "litigation",
              "paralegal", "advocate", "immigration law", "law firm",
              "bar association", "lpo", "legal process outsourcing"),
    "healthcare": ("doctor", "doctors", "physician", "physicians", "dentist",
                   "dental", "clinic", "medical", "healthcare", "health care",
                   "hospital", "chiropractor", "therapist", "therapy",
                   "psychologist", "psychiatrist", "veterinarian", "orthodontist",
                   "dermatologist", "surgeon", "pediatric", "optometrist"),
    "real estate": ("real estate", "realtor", "realtors", "property",
                    "properties", "broker", "brokerage", "mortgage",
                    "apartment", "rental", "landlord", "estate agent"),
    "accounting": ("accountant", "accountants", "accounting", "cpa",
                   "bookkeeping", "bookkeeper", "tax", "auditor", "audit",
                   "payroll", "outsourced accounting", "cpa firm", "bookkeeping firm"),
    "construction": ("contractor", "contractors", "construction", "builder",
                     "builders", "roofing", "roofer", "plumber", "plumbing",
                     "hvac", "electrician", "electrical", "remodeling",
                     "renovation", "landscaping", "flooring", "painting"),
    "marketing": ("marketing", "advertising", "seo", "digital agency", "agency",
                  "branding", "pr firm", "public relations", "media buying",
                  "social media"),
    "technology": ("software", "it services", "technology", "saas", "web design",
                   "web development", "app development", "managed services",
                   "cybersecurity", "cloud", "data", "developers"),
    "finance": ("financial", "finance", "wealth", "investment", "advisor",
                "advisory", "insurance", "bank", "banking", "lending",
                "loans", "credit union", "fintech"),
    "consulting": ("consultant", "consultants", "consulting", "advisory",
                   "management consulting", "strategy"),
    "education": ("school", "schools", "university", "college", "tutoring",
                  "training", "academy", "education", "e-learning"),
    # "bar" alone is far too ambiguous - it collides with bar associations.
    "hospitality": ("restaurant", "restaurants", "cafe", "catering", "hotel",
                    "hotels", "wine bar", "cocktail bar", "brewery", "pub",
                    "banquet", "venue hire"),
    "automotive": ("auto", "automotive", "car dealer", "dealership", "mechanic",
                   "auto repair", "body shop", "tires"),
    "manufacturing": ("manufacturer", "manufacturers", "manufacturing",
                      "industrial", "fabrication", "machining", "supplier",
                      "wholesale", "distributor"),
    "logistics": ("logistics", "freight", "shipping", "trucking", "courier",
                  "warehouse", "supply chain", "moving company", "movers"),
    "beauty": ("salon", "spa", "barber", "beauty", "hair", "nails", "massage",
               "aesthetics", "medspa"),
    "fitness": ("gym", "fitness", "personal trainer", "yoga", "pilates",
                "crossfit", "wellness"),
    "recruitment": ("recruitment", "recruiting", "staffing", "headhunter",
                    "talent", "hr services", "employment agency", "rpo",
                    "recruitment process outsourcing", "bpo", "talent acquisition",
                    "executive search"),
}

US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}

MAJOR_CITIES = (
    "new york", "los angeles", "chicago", "houston", "phoenix", "philadelphia",
    "san antonio", "san diego", "dallas", "san jose", "austin", "jacksonville",
    "fort worth", "columbus", "charlotte", "san francisco", "indianapolis",
    "seattle", "denver", "washington", "boston", "el paso", "nashville",
    "detroit", "oklahoma city", "portland", "las vegas", "memphis",
    "louisville", "baltimore", "milwaukee", "albuquerque", "tucson", "fresno",
    "sacramento", "mesa", "kansas city", "atlanta", "omaha", "raleigh",
    "miami", "long beach", "virginia beach", "oakland", "minneapolis",
    "tulsa", "tampa", "arlington", "new orleans", "wichita", "cleveland",
    "london", "manchester", "birmingham", "leeds", "glasgow", "edinburgh",
    "bristol", "liverpool", "toronto", "vancouver", "montreal", "calgary",
    "ottawa", "sydney", "melbourne", "brisbane", "perth", "auckland",
    "dublin", "singapore", "hong kong", "dubai", "mumbai", "delhi",
    "bangalore", "chennai", "hyderabad", "pune", "kolkata",
)

STOPWORDS = {
    "the", "a", "an", "in", "on", "at", "of", "for", "to", "and", "or",
    "near", "me", "best", "top", "good", "great", "cheap", "affordable",
    "find", "search", "list", "directory", "how", "what", "where", "who",
    "with", "by", "from", "your", "our", "you", "we", "is", "are", "be",
    "local", "area", "services", "service", "companies", "company",
    "reviews", "review", "2024", "2025", "2026", "www", "com", "http",
    "https", "google", "search results", "results",
}


@dataclass(slots=True)
class SearchIntent:
    raw_query: str = ""
    keywords: list[str] = field(default_factory=list)
    industry: str = ""
    business_type: str = ""
    location: str = ""
    city: str = ""
    state: str = ""
    category: str = ""
    confidence: int = 0

    @property
    def is_empty(self) -> bool:
        return not (self.keywords or self.industry or self.location)

    def keyword_tuple(self) -> tuple[str, ...]:
        seen: list[str] = []
        for value in (*self.keywords, self.industry, self.business_type, self.city, self.state, self.location):
            value = (value or "").strip().lower()
            if value and value not in seen:
                seen.append(value)
        return tuple(seen)

    def as_dict(self) -> dict:
        return {
            "raw_query": self.raw_query,
            "keywords": list(self.keywords),
            "industry": self.industry,
            "business_type": self.business_type,
            "location": self.location,
            "city": self.city,
            "state": self.state,
            "category": self.category,
            "confidence": self.confidence,
        }


@dataclass(slots=True)
class SourceAnalysis:
    url: str
    source_type: SourceType = SourceType.UNKNOWN
    intent: SearchIntent = field(default_factory=SearchIntent)
    title: str = ""
    description: str = ""
    is_search_engine: bool = False
    detected_signals: list[str] = field(default_factory=list)
    result_link_count: int = 0
    #: Internal links that look like one-business profile pages.
    profile_link_count: int = 0

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "source_type": self.source_type.value,
            "title": self.title,
            "description": self.description,
            "is_search_engine": self.is_search_engine,
            "signals": list(self.detected_signals),
            "profile_link_count": self.profile_link_count,
            "search_intent": self.intent.as_dict(),
        }


def is_search_engine_url(url: str) -> bool:
    domain = registrable_domain(url)
    if domain in SEARCH_ENGINE_DOMAINS:
        return True
    # Every google.<cctld> variant, plus regional Bing/Yahoo hosts.
    return bool(re.match(r"^(?:google|bing|yahoo|yandex|baidu)\.[a-z.]{2,7}$", domain))


def query_from_url(url: str) -> str:
    """The search phrase carried in the URL, if any."""
    parts = urlsplit(url)
    if not parts.query:
        return ""
    params = parse_qs(parts.query)
    for key in QUERY_PARAMS:
        for value in params.get(key, []):
            value = collapse_whitespace(value)
            # 'q' on non-search sites is often a slug or id; require words.
            if value and len(value) >= 3 and re.search(r"[A-Za-z]{3}", value):
                return value[:300]
    # Some directories put the phrase in the path: /search/immigration-lawyers
    match = re.search(r"/(?:search|find|browse|s)/([A-Za-z0-9\-+% ]{4,80})", parts.path)
    if match:
        return collapse_whitespace(match.group(1).replace("-", " ").replace("+", " "))
    return ""


def classify_source(url: str, page: ParsedPage | None) -> SourceAnalysis:
    """Decide what kind of page we were given."""
    analysis = SourceAnalysis(url=url)
    domain = registrable_domain(url)
    path = (urlsplit(url).path or "/").lower()
    analysis.is_search_engine = is_search_engine_url(url)

    if page is not None:
        analysis.title = page.meta.title[:300]
        analysis.description = page.meta.description[:500]

    signals = analysis.detected_signals

    if analysis.is_search_engine:
        signals.append("search_engine_domain")
        analysis.source_type = SourceType.SEARCH_RESULTS
        analysis.intent = infer_intent(url, page)
        return analysis

    haystack = " ".join(
        filter(None, [analysis.title.lower(), analysis.description.lower(), path, domain])
    )
    page_text = (page.text[:6000].lower() if page is not None else "")

    directory_score = 0
    if any(hint in domain or hint in path for hint in DIRECTORY_DOMAIN_HINTS):
        directory_score += 3
        signals.append("directory_domain_or_path")
    if any(hint in path for hint in DIRECTORY_PATH_HINTS):
        directory_score += 2
        signals.append("directory_path")
    if query_from_url(url):
        directory_score += 2
        signals.append("search_query_in_url")
    if re.search(r"\b(results?|listings?|directory|browse|showing \d+)\b", haystack):
        directory_score += 1
    if re.search(r"showing \d+[\-\s–]+\d+ of \d+|\d+ results? found|\d+ businesses|\d+ companies", page_text):
        directory_score += 3
        signals.append("result_count_text")

    # "Our Team" in a nav bar is not a listing page - virtually every company
    # site has one. The phrase must be in the title/heading/path, or be backed
    # by a page full of person cards.
    professional_score = 0
    heading_text = " ".join(page.meta.h1[:3]).lower() if page is not None else ""
    titleish = f"{haystack} {heading_text}"
    if any(hint in titleish for hint in PROFESSIONAL_LISTING_HINTS):
        professional_score += 3
        signals.append("professional_listing_language")
    elif any(hint in page_text for hint in PROFESSIONAL_LISTING_HINTS):
        professional_score += 1

    # Structural signal: many outbound domains means a listing page; a handful
    # of internal links means a company website.
    external_domains = 0
    internal_links = 0
    profile_links = 0
    if page is not None:
        from ..discovery.url_classifier import UrlKind, classify_url
        from .links import domain_of, normalize_url

        seen_domains: set[str] = set()
        seen_profiles: set[str] = set()
        for raw in page.links():
            absolute = normalize_url(raw.href, url)
            if not absolute:
                continue
            other = domain_of(absolute)
            if not other:
                continue
            if other == domain:
                internal_links += 1
                kind = classify_url(absolute, source_domain=domain, anchor_text=raw.anchor_text)
                if kind is UrlKind.DIRECTORY_PROFILE:
                    seen_profiles.add(absolute.rstrip("/").lower())
            else:
                seen_domains.add(other)
        external_domains = len(seen_domains)
        profile_links = len(seen_profiles)
        analysis.result_link_count = external_domains
        analysis.profile_link_count = profile_links

    if external_domains >= 15:
        directory_score += 3
        signals.append(f"many_external_domains:{external_domains}")
    elif external_domains >= 6:
        directory_score += 1

    # A page that links to dozens of its own profile pages is a listing, even
    # when it exposes almost no external domains. Chambers Associate's "New
    # York's top law firms" links ~60 firm profiles and 2 external domains;
    # without this signal it reads as a single company's website and the firms
    # behind those profiles are never discovered.
    if profile_links >= 20:
        directory_score += 5
        signals.append(f"many_profile_links:{profile_links}")
    elif profile_links >= 8:
        directory_score += 3
        signals.append(f"profile_links:{profile_links}")

    card_count = len(page.cards()) if page is not None else 0
    if card_count >= 8:
        directory_score += 2
        signals.append(f"repeated_cards:{card_count}")

    if professional_score == 1 and card_count >= 4:
        professional_score = 3
        signals.append("professional_listing_cards")

    if directory_score >= 5:
        analysis.source_type = SourceType.DIRECTORY
    elif professional_score >= 3 and external_domains < 15:
        analysis.source_type = SourceType.PROFESSIONAL_LISTING
    elif directory_score >= 3:
        analysis.source_type = SourceType.COMPANY_LISTING
    elif page is not None and internal_links > 0 and external_domains <= 8:
        analysis.source_type = SourceType.COMPANY_WEBSITE
        signals.append("single_company_structure")
    else:
        analysis.source_type = SourceType.UNKNOWN

    analysis.intent = infer_intent(url, page)
    return analysis


def infer_intent(url: str, page: ParsedPage | None) -> SearchIntent:
    """Infer industry/location/keywords. Stays empty when nothing is evident."""
    intent = SearchIntent()

    query = query_from_url(url)
    sources: list[tuple[str, int]] = []
    if query:
        sources.append((query, 3))
        intent.raw_query = query

    if page is not None:
        if page.meta.title:
            sources.append((page.meta.title, 2))
        for heading in page.meta.h1[:2]:
            sources.append((heading, 2))
        if page.meta.description:
            sources.append((page.meta.description, 1))

    if not sources:
        return intent

    blob = " ".join(text for text, _ in sources).lower()
    weighted = " ".join(" ".join([text.lower()] * weight) for text, weight in sources)

    # Industry.
    best_industry, best_hits = "", 0
    for industry, terms in INDUSTRY_MAP.items():
        hits = sum(weighted.count(term) for term in terms)
        if hits > best_hits:
            best_industry, best_hits = industry, hits
    if best_hits:
        intent.industry = best_industry
        intent.confidence += min(40, 12 * best_hits)
        for term in INDUSTRY_MAP[best_industry]:
            if term in blob:
                intent.business_type = term
                break

    # Location.
    city, state = _find_location(blob)
    if city or state:
        intent.city = city
        intent.state = state
        intent.location = ", ".join(p for p in (city.title() if city else "", state) if p)
        intent.confidence += 30

    # Keywords from the query first, page title as fallback.
    keyword_source = query or (page.meta.h1[0] if page is not None and page.meta.h1 else page.meta.title if page is not None else "")
    intent.keywords = _keywords(keyword_source)
    if intent.keywords:
        intent.confidence += 15
    if query:
        intent.confidence += 15

    intent.category = intent.business_type or (intent.keywords[0] if intent.keywords else "")
    intent.confidence = max(0, min(100, intent.confidence))
    return intent


def _find_location(blob: str) -> tuple[str, str]:
    for city in MAJOR_CITIES:
        if re.search(rf"\b{re.escape(city)}\b", blob):
            state = ""
            match = re.search(rf"\b{re.escape(city)}\b[,\s]+([A-Z]{{2}})\b", blob, re.I)
            if match:
                state = match.group(1).upper()
            return city, state
    for name, abbrev in US_STATES.items():
        if re.search(rf"\b{re.escape(name)}\b", blob):
            return "", abbrev
    match = re.search(r"\b(?:in|near|around)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+){0,2})\b", blob.title())
    if match:
        candidate = match.group(1).strip()
        if candidate.lower() not in STOPWORDS and len(candidate) > 2:
            return candidate.lower(), ""
    return "", ""


def _keywords(text: str, limit: int = 8) -> list[str]:
    if not text:
        return []
    text = re.sub(r"[^\w\s\-]", " ", text.lower())
    tokens = [t for t in text.split() if len(t) > 2 and t not in STOPWORDS and not t.isdigit()]
    out: list[str] = []
    for token in tokens:
        if token not in out:
            out.append(token)
        if len(out) >= limit:
            break
    return out


def relevance_for(
    intent: SearchIntent,
    *,
    company_name: str = "",
    domain: str = "",
    text: str = "",
    anchor: str = "",
) -> tuple[int, list[str]]:
    """0-100 relevance of a company against the inferred intent.

    With no intent we return a neutral 50 so nothing is unfairly demoted.
    """
    if intent.is_empty:
        return 50, ["no_intent_inferred"]

    haystack = " ".join(filter(None, [company_name, domain.replace("-", " ").replace(".", " "), text[:4000], anchor])).lower()
    if not haystack.strip():
        return 30, ["no_text_to_match"]

    score = 25
    reasons: list[str] = []

    if intent.industry:
        terms = INDUSTRY_MAP.get(intent.industry, ())
        hits = sum(1 for term in terms if term in haystack)
        if hits:
            score += min(35, 14 * hits)
            reasons.append("industry_match")

    keyword_hits = sum(1 for kw in intent.keywords if kw and kw in haystack)
    if keyword_hits:
        score += min(25, 9 * keyword_hits)
        reasons.append("keyword_match")

    if intent.city and intent.city in haystack:
        score += 18
        reasons.append("location_match")
    elif intent.state and re.search(rf"\b{re.escape(intent.state)}\b", haystack, re.I):
        score += 10
        reasons.append("state_match")

    if not reasons:
        reasons.append("no_intent_signal")
    return max(0, min(100, score)), reasons
