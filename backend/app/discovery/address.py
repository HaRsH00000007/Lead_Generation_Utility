"""Parse a postal address into structured components, once.

Why this exists
---------------
Geography used to be decided by regex-scanning the raw address separately for a
city, then a state, then a country. Each scan was individually reasonable and
together they were wrong, in both directions:

* ``"Buffalo, New York 14201"`` classified as EXACT_CITY for a New York City
  search, because the *state* name "New York" matched the city pattern. That
  inflates in-area counts with firms 400 miles away.
* ``"10 State St, Albany, NY 12207"`` missed its state entirely - and
  ``"500 Indiana Avenue, Chicago, IL"`` matched Indiana, because a street name
  is indistinguishable from a place name once you are scanning free text.

The fix is to stop scanning. An address has structure - ``street, city,
STATE ZIP, country`` - so it is parsed from the right, where that structure is
unambiguous, and every downstream decision reads named fields instead of
guessing from a blob.

Nothing here infers a location. A component that is not present stays empty,
and an address the parser cannot read yields an empty :class:`ParsedAddress`
rather than a plausible one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..scraper.source_analyzer import MAJOR_CITIES, US_STATES

#: Canonical two-letter code -> full state name.
STATE_NAMES: dict[str, str] = {abbrev: name.title() for name, abbrev in US_STATES.items()}

#: Every spelling of a state -> its canonical two-letter code. "ny", "NY" and
#: "new york" all resolve to "NY", so a search and an address always compare on
#: the same footing.
STATE_CODES: dict[str, str] = {}
for _name, _abbrev in US_STATES.items():
    STATE_CODES[_name] = _abbrev
    STATE_CODES[_abbrev.lower()] = _abbrev

#: Canadian provinces, since directories mix them into US listings freely.
PROVINCE_CODES: dict[str, str] = {
    "ontario": "ON", "quebec": "QC", "british columbia": "BC", "alberta": "AB",
    "manitoba": "MB", "saskatchewan": "SK", "nova scotia": "NS",
    "new brunswick": "NB", "newfoundland and labrador": "NL",
    "prince edward island": "PE",
    "on": "ON", "qc": "QC", "bc": "BC", "ab": "AB", "mb": "MB", "sk": "SK",
    "ns": "NS", "nb": "NB", "nl": "NL", "pe": "PE",
}

#: Country spellings -> ISO code. Only names we actually meet in listings.
COUNTRY_CODES: dict[str, str] = {
    "usa": "US", "us": "US", "u.s.": "US", "u.s.a.": "US",
    "united states": "US", "united states of america": "US", "america": "US",
    "canada": "CA", "united kingdom": "GB", "uk": "GB", "u.k.": "GB",
    "england": "GB", "scotland": "GB", "wales": "GB",
    "northern ireland": "GB", "great britain": "GB",
    "ireland": "IE", "india": "IN", "philippines": "PH", "pakistan": "PK",
    "bangladesh": "BD", "sri lanka": "LK", "nepal": "NP", "poland": "PL",
    "ukraine": "UA", "romania": "RO", "bulgaria": "BG", "hungary": "HU",
    "czech republic": "CZ", "germany": "DE", "france": "FR", "spain": "ES",
    "italy": "IT", "netherlands": "NL", "belgium": "BE", "sweden": "SE",
    "norway": "NO", "denmark": "DK", "finland": "FI", "switzerland": "CH",
    "austria": "AT", "portugal": "PT", "greece": "GR", "australia": "AU",
    "new zealand": "NZ", "singapore": "SG", "malaysia": "MY",
    "hong kong": "HK", "china": "CN", "japan": "JP", "south korea": "KR",
    "vietnam": "VN", "indonesia": "ID", "thailand": "TH",
    "united arab emirates": "AE", "uae": "AE", "israel": "IL",
    "south africa": "ZA", "nigeria": "NG", "kenya": "KE", "egypt": "EG",
    "brazil": "BR", "mexico": "MX", "argentina": "AR", "colombia": "CO",
    "chile": "CL", "peru": "PE",
}

#: Words that make a comma-part a street line rather than a place. Without this
#: "10 State St" reads as the state of Washington's neighbour, and
#: "500 Indiana Avenue" reads as Indiana.
STREET_WORDS: frozenset[str] = frozenset({
    "street", "st", "avenue", "ave", "road", "rd", "boulevard", "blvd",
    "drive", "dr", "lane", "ln", "way", "court", "ct", "place", "pl",
    "plaza", "square", "sq", "parkway", "pkwy", "highway", "hwy", "route",
    "terrace", "circle", "cir", "trail", "loop", "suite", "ste", "unit",
    "floor", "fl", "apt", "apartment", "building", "bldg", "po", "box",
    "level", "tower", "block", "house", "office", "sector", "phase",
})

_US_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_UK_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b", re.I)
_CA_POSTCODE = re.compile(r"\b([A-Z]\d[A-Z]\s*\d[A-Z]\d)\b", re.I)

#: "St. Louis", "St Paul", "Saint Petersburg" - a Saint-prefixed place name.
#: Only the capitalised form counts; "st" followed by lower case is far more
#: likely the tail of a street line.
_SAINT_CITY_RE = re.compile(r"^(?:[Ss][Tt]e?\.?|[Ss]aint)\s+[A-Z]")

#: US cities that can vouch for a bare trailing state code ("New York NY").
#: MAJOR_CITIES lists its US cities first; the international block starts at
#: "london".
_US_CITIES: frozenset[str] = frozenset(
    MAJOR_CITIES[: MAJOR_CITIES.index("london")]
    if "london" in MAJOR_CITIES else MAJOR_CITIES
)


@dataclass(slots=True)
class ParsedAddress:
    """The components we could read. Anything absent stays empty."""

    city: str = ""
    state: str = ""            # canonical code where known ("NY"), else as written
    state_name: str = ""       # full name ("New York") when resolvable
    country: str = ""          # ISO code where known ("US")
    postal_code: str = ""
    raw: str = ""

    @property
    def has_place(self) -> bool:
        """True when something usable for geography was found."""
        return bool(self.city or self.state or self.country)

    def as_dict(self) -> dict:
        return {
            "city": self.city, "state": self.state, "state_name": self.state_name,
            "country": self.country, "postal_code": self.postal_code,
        }


def normalize_state(value: str) -> str:
    """Any spelling of a US state or Canadian province -> its canonical code.

    "NY", "ny" and "New York" all return "NY". Returns "" for anything not
    recognised, so an unknown region is never silently treated as a match.
    """
    text = re.sub(r"\s+", " ", (value or "")).strip().lower().rstrip(".")
    if not text:
        return ""
    if text in STATE_CODES:
        return STATE_CODES[text]
    if text in PROVINCE_CODES:
        return PROVINCE_CODES[text]
    return ""


def normalize_country(value: str) -> str:
    """Any spelling of a country -> its ISO code, or "" when unrecognised."""
    text = re.sub(r"\s+", " ", (value or "")).strip().lower().rstrip(".")
    return COUNTRY_CODES.get(text, "")


def state_full_name(code: str) -> str:
    return STATE_NAMES.get((code or "").upper(), "")


def _looks_like_street(part: str) -> bool:
    """True when a comma-part is a street line, not a place name."""
    text = part.strip()
    tokens = re.findall(r"[a-z0-9']+", text.lower())
    if not tokens:
        return True
    # A leading house number is the clearest signal.
    if tokens[0].isdigit() or re.fullmatch(r"\d+[a-z]?", tokens[0]):
        return True
    # "St. Louis" is Saint Louis, not a street: without a house number the
    # leading "St." is a place-name prefix, so only the *remaining* tokens can
    # make this a street line ("St. Charles Street" still is one).
    if _SAINT_CITY_RE.match(text):
        return any(token in STREET_WORDS for token in tokens[1:])
    return any(token in STREET_WORDS for token in tokens)


def _strip_postal(part: str) -> tuple[str, str]:
    """(remainder, postal_code) - pull any postcode out of a comma-part."""
    for pattern in (_US_ZIP, _CA_POSTCODE, _UK_POSTCODE):
        match = pattern.search(part)
        if match:
            postal = match.group(1).upper()
            return (part[: match.start()] + " " + part[match.end():]).strip(" ,"), postal
    return part.strip(" ,"), ""


def parse_address(address: str, *, hint_country: str = "") -> ParsedAddress:
    """Read ``street, city, STATE ZIP, country`` from the right.

    Parsing right-to-left is what makes this reliable: the tail of an address
    is structured even when the head is free text, so a street name can never
    be mistaken for the state and a state name can never be mistaken for the
    city.
    """
    raw = re.sub(r"\s+", " ", (address or "")).strip(" ,;")
    if not raw:
        return ParsedAddress(raw="")

    result = ParsedAddress(raw=raw)
    parts = [p.strip() for p in re.split(r"[,;\n|]+", raw) if p.strip()]
    if not parts:
        return result

    # --- country: only ever the last part ---------------------------------
    country = normalize_country(parts[-1])
    if country and len(parts) > 1:
        result.country = country
        parts.pop()
    elif country and len(parts) == 1:
        # The whole address is just a country name.
        result.country = country
        return result

    if not parts:
        return result

    # --- postal code, from the tail ---------------------------------------
    tail, postal = _strip_postal(parts[-1])
    if postal:
        result.postal_code = postal
        if tail:
            parts[-1] = tail
        else:
            parts.pop()
    if not parts:
        # A bare ZIP still tells us the country.
        if result.postal_code and _US_ZIP.fullmatch(result.postal_code) and not result.country:
            result.country = "US"
        return result

    # --- state / province -------------------------------------------------
    state = normalize_state(parts[-1])
    if state:
        result.state = state
        result.state_name = state_full_name(state)
        parts.pop()
    else:
        # "New York NY" or "Albany NY 12207" - a trailing code inside the last
        # part, with no comma to vouch for it. That shape lies: "New Delhi IN"
        # ends in India's ISO code, not Indiana. The code is only believed
        # with corroboration - a US ZIP (or Canadian postcode) already read
        # from the address, or a recognised US city standing in front of it.
        match = re.search(r"\b([A-Za-z]{2})$", parts[-1])
        if match:
            candidate = normalize_state(match.group(1))
            head = parts[-1][: match.start()].strip(" ,.").lower()
            corroborated = bool(
                (result.postal_code
                 and (_US_ZIP.fullmatch(result.postal_code)
                      or _CA_POSTCODE.fullmatch(result.postal_code)))
                or head in _US_CITIES
            )
            if candidate and corroborated:
                result.state = candidate
                result.state_name = state_full_name(candidate)
                parts[-1] = parts[-1][: match.start()].strip(" ,")
                if not parts[-1]:
                    parts.pop()

    # --- city: the last remaining part that is not a street line ----------
    for part in reversed(parts):
        if _looks_like_street(part):
            continue
        result.city = part.strip(" ,.")
        break

    # A US state or ZIP implies the country when nothing said otherwise.
    if not result.country and (result.state in STATE_NAMES or
                               (result.postal_code and _US_ZIP.fullmatch(result.postal_code))):
        result.country = "US"
    if not result.country and hint_country:
        result.country = normalize_country(hint_country) or ""

    return result


def merge_address(
    *,
    city: str = "",
    state: str = "",
    country: str = "",
    postal_code: str = "",
    address: str = "",
) -> ParsedAddress:
    """Combine explicit fields with a parsed address, fields winning.

    Structured data (a JSON-LD ``PostalAddress``) is more trustworthy than a
    free-text line, so an explicit ``addressLocality`` is never overwritten by
    something the parser inferred from prose.
    """
    parsed = parse_address(address)

    explicit_state = normalize_state(state)
    explicit_country = normalize_country(country)

    merged = ParsedAddress(
        city=(city or parsed.city).strip(),
        state=explicit_state or parsed.state,
        country=explicit_country or parsed.country,
        postal_code=(postal_code or parsed.postal_code).strip(),
        raw=parsed.raw or address,
    )
    # An unrecognised state string is still worth keeping verbatim - it just
    # cannot be compared by code.
    if not merged.state and state.strip():
        merged.state = state.strip()
    merged.state_name = state_full_name(merged.state)
    if not merged.country and merged.state in STATE_NAMES:
        merged.country = "US"
    return merged


__all__ = [
    "COUNTRY_CODES",
    "PROVINCE_CODES",
    "STATE_CODES",
    "STATE_NAMES",
    "ParsedAddress",
    "merge_address",
    "normalize_country",
    "normalize_state",
    "parse_address",
    "state_full_name",
]
