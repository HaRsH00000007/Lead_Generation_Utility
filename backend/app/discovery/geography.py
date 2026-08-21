"""Geographic ranking of discovered businesses, before anything is crawled.

The problem this solves, measured on an accounting run: a New York search
returned 8 in-area leads against 184 out-of-area. Not because extraction was
wrong - because the sources are global. The Manifest's accounting listing has no
location filter at all, so a NYC query opened a worldwide directory, crawled
whatever appeared first, and only then asked where those companies were. Roughly
97% of the crawl and browser budget went on companies that could never qualify.

The fix is to spend the budget in a different order. Every candidate already
carries whatever location the listing and profile published, so it can be
ranked *before* its website is fetched:

    EXACT_CITY -> METRO_AREA -> STATE -> COUNTRY -> UNKNOWN -> OUT_OF_AREA

Two rules this module will not break:

* **Nothing is invented.** A tier is only ever assigned from text the company
  actually published. The searched city never becomes the company's city.
* **UNKNOWN is not discarded.** A firm that publishes no address may still be
  local; it simply ranks below one that proved it. Out-of-area candidates are
  ranked last rather than dropped, so a thin run still returns them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

from .address import (
    STATE_NAMES,
    merge_address,
    normalize_country,
    normalize_state,
    parse_address,
)

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Cities that form one metro. A Brooklyn firm answers a New York City search.
METRO_MEMBERS: dict[str, frozenset[str]] = {
    "new york city": frozenset({
        "new york", "nyc", "manhattan", "brooklyn", "queens", "bronx",
        "staten island", "long island city", "harlem", "astoria", "flushing",
        "yonkers", "jersey city", "hoboken", "newark", "white plains",
        "new rochelle", "mount vernon",
    }),
    "los angeles": frozenset({
        "hollywood", "santa monica", "pasadena", "long beach", "beverly hills",
        "burbank", "glendale", "culver city", "inglewood", "torrance",
    }),
    "chicago": frozenset({"evanston", "oak park", "naperville", "schaumburg", "skokie"}),
    "san francisco": frozenset({
        "oakland", "berkeley", "palo alto", "san jose", "san mateo",
        "silicon valley", "mountain view", "sunnyvale", "redwood city",
    }),
    "boston": frozenset({"cambridge", "somerville", "brookline", "newton", "quincy"}),
    "washington": frozenset({"arlington", "alexandria", "bethesda", "silver spring",
                             "rockville", "mclean", "reston"}),
    "miami": frozenset({"miami beach", "coral gables", "fort lauderdale", "hialeah",
                        "aventura", "doral"}),
    "dallas": frozenset({"fort worth", "plano", "irving", "frisco", "richardson"}),
    "houston": frozenset({"sugar land", "the woodlands", "katy", "pearland"}),
    "atlanta": frozenset({"buckhead", "marietta", "alpharetta", "decatur", "sandy springs"}),
    "seattle": frozenset({"bellevue", "redmond", "tacoma", "kirkland", "everett"}),
    "philadelphia": frozenset({"center city", "king of prussia", "cherry hill", "camden"}),
    "london": frozenset({"city of london", "westminster", "canary wharf", "camden",
                         "islington", "shoreditch", "croydon"}),
}

#: City -> state, so a query naming only a city still implies its state.
CITY_STATE: dict[str, str] = {
    "new york city": "NY", "new york": "NY", "brooklyn": "NY", "queens": "NY",
    "bronx": "NY", "manhattan": "NY", "staten island": "NY", "yonkers": "NY",
    "los angeles": "CA", "san francisco": "CA", "san diego": "CA", "san jose": "CA",
    "chicago": "IL", "houston": "TX", "dallas": "TX", "austin": "TX",
    "san antonio": "TX", "fort worth": "TX", "philadelphia": "PA",
    "phoenix": "AZ", "boston": "MA", "seattle": "WA", "denver": "CO",
    "miami": "FL", "tampa": "FL", "jacksonville": "FL", "orlando": "FL",
    "atlanta": "GA", "detroit": "MI", "minneapolis": "MN", "cleveland": "OH",
    "columbus": "OH", "charlotte": "NC", "raleigh": "NC", "nashville": "TN",
    "memphis": "TN", "baltimore": "MD", "washington": "DC", "las vegas": "NV",
    "portland": "OR", "milwaukee": "WI", "kansas city": "MO", "new orleans": "LA",
    "salt lake city": "UT", "pittsburgh": "PA",
}

_US_NAMES = frozenset({"us", "usa", "u.s", "u.s.a", "united states",
                       "united states of america", "america"})

#: Country names whose appearance in an address is decisive evidence of being
#: outside a US search. Deliberately explicit rather than inferred.
_COUNTRY_WORDS: dict[str, str] = {
    "india": "IN", "philippines": "PH", "pakistan": "PK", "bangladesh": "BD",
    "poland": "PL", "ukraine": "UA", "romania": "RO", "bulgaria": "BG",
    "australia": "AU", "new zealand": "NZ", "singapore": "SG", "malaysia": "MY",
    "united kingdom": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "ireland": "IE", "canada": "CA", "germany": "DE", "france": "FR",
    "spain": "ES", "italy": "IT", "netherlands": "NL", "sweden": "SE",
    "south africa": "ZA", "nigeria": "NG", "kenya": "KE", "egypt": "EG",
    "united arab emirates": "AE", "china": "CN", "hong kong": "HK",
    "japan": "JP", "brazil": "BR", "mexico": "MX", "argentina": "AR",
    "colombia": "CO", "chile": "CL", "vietnam": "VN", "indonesia": "ID",
    "thailand": "TH", "sri lanka": "LK", "nepal": "NP", "israel": "IL",
}


class GeoTier(str, Enum):
    """How well a company's published location answers the search."""

    EXACT_CITY = "EXACT_CITY"
    METRO_AREA = "METRO_AREA"
    STATE = "STATE"
    COUNTRY = "COUNTRY"
    UNKNOWN = "UNKNOWN"
    OUT_OF_AREA = "OUT_OF_AREA"

    @property
    def rank(self) -> int:
        """Crawl order. Lower is crawled first."""
        return _TIER_RANK[self]

    @property
    def is_qualified(self) -> bool:
        """True when the company proved it is inside the target geography."""
        return self in (GeoTier.EXACT_CITY, GeoTier.METRO_AREA, GeoTier.STATE)


_TIER_RANK: dict[GeoTier, int] = {
    GeoTier.EXACT_CITY: 0,
    GeoTier.METRO_AREA: 1,
    GeoTier.STATE: 2,
    GeoTier.COUNTRY: 3,
    GeoTier.UNKNOWN: 4,
    GeoTier.OUT_OF_AREA: 5,
}


class GeoConfidence(str, Enum):
    """Where the location evidence came from. Never a guess."""

    STRUCTURED_DATA = "structured_data"      # JSON-LD / schema.org PostalAddress
    DIRECTORY_LISTING = "directory_listing"
    COMPANY_PROFILE = "company_profile"
    COMPANY_WEBSITE = "company_website"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class GeoVerdict:
    """The geographic assessment of one company."""

    tier: GeoTier = GeoTier.UNKNOWN
    confidence: GeoConfidence = GeoConfidence.UNKNOWN
    #: The company's own published location, verbatim. Never the searched city.
    matched_on: str = ""
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "tier": self.tier.value,
            "confidence": self.confidence.value,
            "matched_on": self.matched_on,
            "reasons": list(self.reasons),
        }


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip().lower().rstrip(".")


def target_geography(
    search_city: str = "", search_state: str = "", search_country: str = ""
) -> tuple[str, str, str]:
    """Fill in what the query implied but did not say.

    "New York City" implies NY, which implies the US. This expands the search
    *target* only - nothing is asserted about any company.
    """
    city = _norm(search_city)
    state = _norm(search_state) or _norm(CITY_STATE.get(city, ""))
    country = _norm(search_country)
    if not country and (city in CITY_STATE or state):
        country = "us"
    return city, state, country


def classify_geography(
    *,
    company_city: str = "",
    company_state: str = "",
    company_country: str = "",
    company_address: str = "",
    company_postal_code: str = "",
    search_city: str = "",
    search_state: str = "",
    search_country: str = "",
    confidence: GeoConfidence = GeoConfidence.UNKNOWN,
) -> GeoVerdict:
    """Place a company against the searched geography, from its own text only.

    The address is parsed into named components *once* (see
    :mod:`app.discovery.address`) and every comparison below reads those
    fields. Nothing regex-scans the raw address, which is what previously made
    ``"Buffalo, New York 14201"`` look like a New York City firm - the state
    name matched the city test - and made ``"10 State St, Albany"`` lose its
    state to a street name.

    Returns ``UNKNOWN`` when the company published nothing readable. That is an
    absence of evidence, not evidence of being elsewhere, and is never turned
    into a match.
    """
    want_city, want_state_raw, want_country_raw = target_geography(
        search_city, search_state, search_country
    )
    want_state = normalize_state(want_state_raw)
    want_country = normalize_country(want_country_raw) or (
        "US" if want_state in STATE_NAMES else ""
    )
    if not (want_city or want_state or want_country):
        return GeoVerdict(GeoTier.UNKNOWN, confidence, "", ["no_search_location"])

    addr = merge_address(
        city=company_city,
        state=company_state,
        country=company_country,
        postal_code=company_postal_code,
        address=company_address,
    )
    if not addr.has_place:
        return GeoVerdict(GeoTier.UNKNOWN, GeoConfidence.UNKNOWN, "",
                          ["no_published_location"])

    matched_on = ", ".join(p for p in (addr.city, addr.state or addr.state_name,
                                       addr.country) if p)
    city = _norm(addr.city)

    # --- country is the cheapest disqualifier -----------------------------
    if want_country and addr.country and addr.country != want_country:
        return GeoVerdict(GeoTier.OUT_OF_AREA, confidence, matched_on,
                          [f"country:{addr.country}"])

    # --- exact city -------------------------------------------------------
    if want_city and city:
        forms = {f for f in (want_city, want_city.replace(" city", "").strip()) if f}
        if city in forms:
            return GeoVerdict(GeoTier.EXACT_CITY, confidence, matched_on, ["city"])

        # --- metro area ---------------------------------------------------
        for metro, members in METRO_MEMBERS.items():
            if want_city != metro and want_city not in members:
                continue
            if city in members or city == metro:
                return GeoVerdict(GeoTier.METRO_AREA, confidence, matched_on,
                                  [f"metro:{city}"])
            break

    # --- state ------------------------------------------------------------
    if want_state and addr.state:
        if addr.state == want_state:
            return GeoVerdict(GeoTier.STATE, confidence, matched_on, ["state"])
        # A specific state was asked for and this is a different one. Same
        # country is not a consolation: "accounting firms in New York City"
        # is not answered by an Illinois firm.
        return GeoVerdict(GeoTier.OUT_OF_AREA, confidence, matched_on,
                          [f"state:{addr.state}"])

    # --- country ----------------------------------------------------------
    # Only reachable when the company's state is unknown, so this is the best
    # evidence available rather than a downgrade from a state mismatch.
    if want_country and addr.country == want_country:
        return GeoVerdict(GeoTier.COUNTRY, confidence, matched_on, ["country"])

    if addr.has_place:
        return GeoVerdict(GeoTier.OUT_OF_AREA, confidence, matched_on,
                          ["published_location_did_not_match"])
    return GeoVerdict(GeoTier.UNKNOWN, GeoConfidence.UNKNOWN, "", ["location_unreadable"])


def classify_candidate(candidate, intent) -> GeoVerdict:
    """Assess a BusinessCandidate using whatever the source published.

    ``confidence`` records *where* the evidence came from, so a lead can say
    whether its geography rests on a directory listing or the company's own site.
    """
    has_location = bool(getattr(candidate, "city", "") or getattr(candidate, "address", ""))
    if has_location:
        confidence = (GeoConfidence.COMPANY_PROFILE
                      if getattr(candidate, "profile_url", "")
                      else GeoConfidence.DIRECTORY_LISTING)
    else:
        confidence = GeoConfidence.UNKNOWN

    return classify_geography(
        company_city=getattr(candidate, "city", ""),
        company_state=getattr(candidate, "state", ""),
        company_country=getattr(candidate, "country", ""),
        company_address=getattr(candidate, "address", ""),
        company_postal_code=getattr(candidate, "postal_code", ""),
        search_city=getattr(intent, "city", ""),
        search_state=getattr(intent, "state", ""),
        search_country=getattr(intent, "country", ""),
        confidence=confidence,
    )


def rank_candidates(candidates: list, intent) -> list[tuple[object, GeoVerdict]]:
    """Order candidates so the crawl budget goes to the most qualified first.

    Out-of-area candidates are kept, at the back: a run whose sources are all
    global should still return something, and the caller decides where to stop.
    """
    assessed = [(c, classify_candidate(c, intent)) for c in candidates]
    assessed.sort(key=lambda pair: (
        pair[1].tier.rank,
        -getattr(pair[0], "relevance", 0),
        (getattr(pair[0], "company_name", "") or "").lower(),
    ))
    return assessed


def tier_counts(verdicts) -> dict[str, int]:
    """{tier: count} over verdicts or tiers, for reporting."""
    counts = {tier.value: 0 for tier in GeoTier}
    for item in verdicts:
        tier = item.tier if isinstance(item, GeoVerdict) else item
        counts[GeoTier(tier).value] += 1
    return counts


__all__ = [
    "CITY_STATE",
    "METRO_MEMBERS",
    "GeoConfidence",
    "GeoTier",
    "GeoVerdict",
    "classify_candidate",
    "classify_geography",
    "rank_candidates",
    "target_geography",
    "tier_counts",
]
