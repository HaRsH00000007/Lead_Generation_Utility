"""Expand one StructuredIntent into many public-web queries.

Two different kinds of query come out of here and they are used differently:

* **Prospect queries** ("law offices New York City") describe the businesses we
  ultimately want. They are matched against listing text to judge relevance.
* **Source queries** ("attorney directory New York City") describe the *pages*
  that list those businesses. They are what we feed to a source's own public
  search form, because a directory's search box finds listings, not prospects.

Everything is derived from the parsed intent at runtime. There is no table
keyed on "law firms in New York City" - the synonym groups, metro sub-areas and
source nouns below are generic vocabularies that compose for any query.
"""

from __future__ import annotations

import re

from .models import QueryVariation, StructuredIntent

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Interchangeable ways of naming the same kind of business. Written in the
# singular; plurals are generated. Order inside a group is preference order.
BUSINESS_SYNONYMS: tuple[tuple[str, ...], ...] = (
    ("law firm", "law office", "lawyer", "attorney", "legal practice",
     "law practice", "legal firm", "legal service", "solicitor", "barrister",
     "advocate", "lpo firm", "lpo company"),
    ("accounting firm", "accountant", "cpa firm", "cpa", "bookkeeper",
     "tax advisor", "tax preparer", "auditor", "accounting practice",
     "outsourced accounting firm", "virtual accounting firm"),
    ("marketing agency", "advertising agency", "digital agency",
     "creative agency", "seo agency", "pr firm", "branding agency",
     "media agency", "design studio"),
    ("software company", "software development company", "it company",
     "it services company", "web development company", "web design company",
     "app developer", "technology company", "managed service provider"),
    ("consulting firm", "consultant", "consultancy", "advisory firm",
     "management consultant", "business consultant"),
    ("medical practice", "clinic", "doctor", "physician", "medical center",
     "health center", "practitioner"),
    ("dentist", "dental practice", "dental clinic", "orthodontist",
     "dental surgeon", "dental office"),
    ("real estate agency", "real estate agent", "realtor", "brokerage",
     "real estate broker", "property manager", "estate agent"),
    ("construction company", "contractor", "builder", "general contractor",
     "building company", "remodeler"),
    ("roofing company", "roofer", "roofing contractor"),
    ("plumber", "plumbing company", "plumbing contractor"),
    ("electrician", "electrical contractor", "electrical company"),
    ("hvac company", "hvac contractor", "heating and cooling company",
     "air conditioning company"),
    ("landscaper", "landscaping company", "lawn care company"),
    ("insurance agency", "insurance broker", "insurance agent"),
    ("financial advisor", "financial planner", "wealth manager",
     "investment advisor", "investment firm", "financial adviser"),
    ("mortgage broker", "mortgage lender", "loan officer"),
    ("recruitment agency", "recruiting firm", "staffing agency",
     "staffing firm", "employment agency", "headhunter", "talent agency",
     "rpo company", "rpo agency", "rpo provider", "recruitment process outsourcing firm",
     "talent acquisition firm", "executive search firm"),
    ("restaurant", "eatery", "bistro", "dining establishment"),
    ("cafe", "coffee shop", "coffeehouse"),
    ("caterer", "catering company", "catering service"),
    ("hotel", "boutique hotel", "inn", "lodging"),
    ("salon", "hair salon", "beauty salon", "barbershop"),
    ("spa", "day spa", "medspa", "wellness spa"),
    ("gym", "fitness studio", "fitness center", "health club",
     "personal trainer", "yoga studio"),
    ("manufacturer", "manufacturing company", "fabricator", "industrial supplier"),
    ("distributor", "wholesaler", "supplier", "wholesale distributor"),
    ("logistics company", "freight company", "trucking company",
     "shipping company", "courier", "third party logistics provider"),
    ("moving company", "mover", "relocation company"),
    ("auto dealer", "car dealership", "dealership", "auto dealership"),
    ("auto repair shop", "mechanic", "body shop", "car repair shop"),
    ("veterinarian", "veterinary clinic", "animal hospital"),
    ("chiropractor", "chiropractic clinic"),
    ("therapist", "counselor", "psychotherapist", "counseling practice"),
    ("psychologist", "psychiatrist", "mental health practice"),
    ("school", "academy", "private school", "training provider"),
    ("university", "college", "higher education institution"),
    ("tutoring company", "tutor", "tutoring center", "learning center"),
    ("nonprofit", "charity", "foundation", "nonprofit organization"),
    ("association", "professional association", "trade association",
     "industry association"),
    ("architect", "architecture firm", "architectural practice"),
    ("engineering firm", "engineer", "engineering consultancy"),
    ("printing company", "printer", "print shop"),
    ("security company", "security firm", "security services provider"),
    ("cleaning company", "cleaning service", "janitorial company"),
    ("event planner", "event management company", "event planning company"),
    ("photographer", "photography studio", "photo studio"),
    ("travel agency", "travel agent", "tour operator"),
    ("pharmacy", "chemist", "drugstore"),
    ("bank", "credit union", "lender", "financial institution"),
)

# Sub-areas worth querying separately. A metro's boroughs, boroughs' names and
# well-known districts multiply coverage without inventing places.
METRO_SUBAREAS: dict[str, tuple[str, ...]] = {
    "new york city": ("manhattan", "brooklyn", "queens", "bronx",
                      "staten island", "long island"),
    "new york": ("manhattan", "brooklyn", "queens", "bronx", "staten island"),
    "los angeles": ("hollywood", "santa monica", "pasadena", "long beach",
                    "beverly hills", "burbank"),
    "chicago": ("the loop", "lincoln park", "evanston", "oak park", "naperville"),
    "san francisco": ("oakland", "berkeley", "palo alto", "san jose",
                      "silicon valley", "san mateo"),
    "boston": ("cambridge", "somerville", "brookline", "newton", "quincy"),
    "washington": ("arlington", "alexandria", "bethesda", "silver spring"),
    "miami": ("miami beach", "coral gables", "fort lauderdale", "hialeah"),
    "houston": ("sugar land", "the woodlands", "katy", "pearland"),
    "dallas": ("fort worth", "plano", "irving", "arlington", "frisco"),
    "atlanta": ("buckhead", "marietta", "alpharetta", "decatur"),
    "seattle": ("bellevue", "redmond", "tacoma", "kirkland"),
    "denver": ("aurora", "boulder", "lakewood", "littleton"),
    "phoenix": ("scottsdale", "tempe", "mesa", "chandler", "glendale"),
    "philadelphia": ("center city", "king of prussia", "cherry hill"),
    "detroit": ("dearborn", "troy", "southfield", "ann arbor"),
    "london": ("city of london", "westminster", "canary wharf", "camden",
               "islington", "shoreditch"),
    "toronto": ("north york", "scarborough", "etobicoke", "mississauga"),
    "sydney": ("parramatta", "north sydney", "bondi", "chatswood"),
    "melbourne": ("st kilda", "richmond", "docklands", "south yarra"),
    "dubai": ("deira", "jumeirah", "business bay", "dubai marina"),
    "mumbai": ("andheri", "bandra", "navi mumbai", "thane"),
    "delhi": ("new delhi", "gurgaon", "noida", "south delhi"),
    "bangalore": ("whitefield", "koramangala", "electronic city"),
    "singapore": ("central business district", "jurong", "tampines"),
}

# Shorthand a directory's own search box may index better than the full name.
CITY_SHORTHAND: dict[str, tuple[str, ...]] = {
    "new york city": ("nyc", "new york"),
    "los angeles": ("la",),
    "san francisco": ("sf", "bay area"),
    "washington": ("dc", "washington dc"),
    "philadelphia": ("philly",),
    "las vegas": ("vegas",),
    "new orleans": ("nola",),
}

# Nouns that name a *page listing businesses* rather than a business. These are
# what turn a prospect query into a source-discovery query.
SOURCE_NOUNS: tuple[str, ...] = (
    "directory",
    "association",
    "member directory",
    "listings",
    "chamber of commerce",
    "association directory",
    "professional directory",
    "top firms",
    "best firms",
    "find a professional",
)

# Source nouns that read naturally *before* the location instead of after.
_PREFIX_SOURCE_NOUNS = frozenset({"top firms", "best firms", "find a professional"})

_WORD_RE = re.compile(r"[a-z]+")


# ---------------------------------------------------------------------------
# Synonym index
# ---------------------------------------------------------------------------

def _singular(term: str) -> str:
    """Best-effort singular of the last word only ('law firms' -> 'law firm')."""
    head, _, last = term.rpartition(" ")
    if last.endswith("ies") and len(last) > 4:
        last = last[:-3] + "y"
    elif last.endswith(("ses", "xes", "zes", "ches", "shes")):
        last = last[:-2]
    elif last.endswith("s") and not last.endswith(("ss", "us", "is")):
        last = last[:-1]
    return f"{head} {last}".strip() if head else last


def _plural(term: str) -> str:
    """Best-effort plural of the last word only."""
    head, _, last = term.rpartition(" ")
    if not last:
        return term
    if last.endswith("y") and len(last) > 2 and last[-2] not in "aeiou":
        last = last[:-1] + "ies"
    elif last.endswith(("s", "x", "z", "ch", "sh")):
        last = last + "es"
    else:
        last = last + "s"
    return f"{head} {last}".strip() if head else last


def _build_index() -> dict[str, tuple[str, ...]]:
    """singular term -> its synonym group, for both singular and plural keys."""
    index: dict[str, tuple[str, ...]] = {}
    for group in BUSINESS_SYNONYMS:
        for term in group:
            index.setdefault(term, group)
            index.setdefault(_plural(term), group)
    return index


_SYNONYM_INDEX = _build_index()


def synonyms_for(business_type: str) -> tuple[str, ...]:
    """The synonym group for a business type, most preferred first.

    Falls back to the term itself so an unknown business type still produces a
    usable query rather than nothing.
    """
    term = (business_type or "").strip().lower()
    if not term:
        return ()
    group = _SYNONYM_INDEX.get(term) or _SYNONYM_INDEX.get(_singular(term))
    if group:
        # Put whatever the user actually said first.
        singular = _singular(term)
        ordered = [singular] + [t for t in group if t != singular]
        return tuple(ordered)
    return (_singular(term),)


# ---------------------------------------------------------------------------
# Location variants
# ---------------------------------------------------------------------------

def location_variants(intent: StructuredIntent, *, include_subareas: bool = True) -> list[str]:
    """Every way of naming the requested place, broadest first.

    Empty when the intent names no location - a nationwide query is legitimate
    and must not be silently pinned to a city we invented.
    """
    city = (intent.city or "").strip().lower()
    state = (intent.state or "").strip()
    out: list[str] = []

    def add(value: str) -> None:
        value = re.sub(r"\s+", " ", (value or "")).strip()
        if value and value not in out:
            out.append(value)

    if city:
        add(city)
        if state:
            add(f"{city} {state}")
        for short in CITY_SHORTHAND.get(city, ()):
            add(short)
    if state and not city:
        add(state)
    if include_subareas and city:
        for area in METRO_SUBAREAS.get(city, ()):
            add(area)
    if not out and intent.location:
        add(intent.location.lower())
    return out


# ---------------------------------------------------------------------------
# Expansion
# ---------------------------------------------------------------------------

def expand(
    intent: StructuredIntent,
    *,
    limit: int = 48,
    max_synonyms: int = 8,
    max_locations: int = 8,
    include_source_queries: bool = True,
) -> list[QueryVariation]:
    """Expand an intent into weighted query variations, best first.

    Weights are scheduling priorities, not confidence. Source queries score
    highest because they are the ones that actually find new listing pages.
    """
    variations: list[QueryVariation] = []
    seen: set[str] = set()

    def add(query: str, kind: str, weight: int, *, city: str = "", business_type: str = "") -> None:
        query = re.sub(r"\s+", " ", (query or "")).strip()
        if not query or len(query) < 3:
            return
        key = query.lower()
        if key in seen:
            return
        seen.add(key)
        variations.append(
            QueryVariation(
                query=query,
                kind=kind,
                weight=max(0, min(100, weight)),
                city=city,
                business_type=business_type,
            )
        )

    raw = (intent.raw_query or "").strip()
    if raw:
        add(raw, "base", 100)

    business_terms = synonyms_for(intent.business_type)[:max_synonyms]
    if not business_terms and intent.industry:
        business_terms = (intent.industry,)
    service = (intent.service or "").strip().lower()
    locations = location_variants(intent)[:max_locations]

    # Primary location first, sub-areas after: sub-areas are a widening pass and
    # should never outrank the place the user actually asked for.
    primary = locations[0] if locations else ""

    for b_index, term in enumerate(business_terms):
        plural = _plural(term)
        # Synonym x location. Weight decays with synonym distance and with how
        # far the location is from the one the user named.
        for l_index, place in enumerate(locations or [""]):
            weight = 90 - (b_index * 6) - (l_index * 4)
            if service and b_index == 0:
                add(f"{service} {plural} {place}".strip(), "service", weight + 4,
                    city=place, business_type=term)
            add(f"{plural} {place}".strip(),
                "synonym" if b_index else ("geo" if l_index else "base"),
                weight, city=place, business_type=term)

    # Source-oriented queries. These go to a directory's own search box, so they
    # pair the business noun with a "page that lists things" noun.
    if include_source_queries:
        for b_index, term in enumerate(business_terms[: max(2, max_synonyms // 2)]):
            for n_index, noun in enumerate(SOURCE_NOUNS):
                weight = 95 - (b_index * 5) - (n_index * 3)
                if noun in _PREFIX_SOURCE_NOUNS:
                    add(f"{noun} {_plural(term)} {primary}".strip(), "source", weight,
                        city=primary, business_type=term)
                else:
                    add(f"{term} {noun} {primary}".strip(), "source", weight,
                        city=primary, business_type=term)
        if intent.industry and primary:
            add(f"{intent.industry} directory {primary}", "source", 88, city=primary)

    # Bare keywords are the last resort for an intent we could not decompose.
    if not business_terms and intent.keywords:
        add(" ".join(intent.keywords[:5]), "base", 60)

    variations.sort(key=lambda v: (-v.weight, len(v.query)))
    return variations[:limit]


def prospect_queries(variations: list[QueryVariation]) -> list[QueryVariation]:
    """Only the variations that describe businesses, not listing pages."""
    return [v for v in variations if v.kind != "source"]


def source_queries(variations: list[QueryVariation]) -> list[QueryVariation]:
    """Only the variations that describe pages listing businesses."""
    return [v for v in variations if v.kind == "source"]


__all__ = [
    "BUSINESS_SYNONYMS",
    "METRO_SUBAREAS",
    "SOURCE_NOUNS",
    "expand",
    "location_variants",
    "prospect_queries",
    "source_queries",
    "synonyms_for",
]
