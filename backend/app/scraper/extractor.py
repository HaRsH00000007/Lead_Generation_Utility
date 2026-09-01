"""Contact extraction: emails, phones, people, addresses, company identity.

The rules that matter:

* Never fabricate. A pattern-guessed address is only ever emitted as an
  ``inferred`` record, clearly flagged, and only when explicitly enabled.
* Associate a name with an email only when the DOM says they belong together
  (same card, same container, same paragraph, adjacent heading) or when the
  local part itself spells the name out.
* Read every surface a public email can hide in: text, mailto, attributes,
  JSON-LD, microdata and publicly readable obfuscation like "john [at] x.com".
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from selectolax.parser import Node

from ..constants import (
    JOB_TITLE_KEYWORDS,
    NAME_PREFIXES,
    NAME_STOPWORDS,
    NAME_SUFFIXES,
    SOCIAL_DOMAINS,
    EmailType,
    ExtractionMethod,
)
from .parser import ParsedPage, collapse_whitespace, extract_microdata, node_text
from .validators import (
    EMAIL_RE,
    classify_email_type,
    is_valid_email,
    registrable_domain,
)

# --- email obfuscation ------------------------------------------------------
# Matches "john [at] example [dot] com", "john (at) example.com", etc.
_AT = r"\s*(?:\[|\(|\{)?\s*(?:at|@)\s*(?:\]|\)|\})?\s*"
_DOT = r"\s*(?:\[|\(|\{)?\s*(?:dot|punkt|\.)\s*(?:\]|\)|\})?\s*"
OBFUSCATED_EMAIL_RE = re.compile(
    rf"([A-Za-z0-9][A-Za-z0-9._%+\-]{{0,62}}){_AT}"
    rf"([A-Za-z0-9][A-Za-z0-9\-]{{0,61}})(?:{_DOT}([A-Za-z0-9][A-Za-z0-9\-]{{0,61}}))*"
    rf"{_DOT}([A-Za-z]{{2,24}})\b",
    re.I,
)
# Require a *deliberate* obfuscation marker: a bracketed at/dot, or the word
# "dot" spelled out. A bare " at " with ordinary full stops is not enough -
# prose like "confidence at scale. Below..." would otherwise be read as
# "confidence@scale.below".
OBFUSCATION_MARKER_RE = re.compile(
    r"[\[\(\{]\s*(?:at|dot)\s*[\]\)\}]|\s+dot\s+", re.I
)

# Obfuscated matches are the lowest-confidence source, so we additionally
# require a plausible TLD before believing one.
COMMON_TLDS = {
    "com", "net", "org", "edu", "gov", "mil", "int", "info", "biz", "io",
    "co", "uk", "us", "ca", "au", "de", "fr", "es", "it", "nl", "be", "ch",
    "at", "se", "no", "dk", "fi", "pl", "cz", "ie", "pt", "gr", "ru", "ua",
    "in", "cn", "jp", "kr", "sg", "hk", "tw", "my", "ph", "th", "vn", "id",
    "nz", "za", "ng", "ke", "eg", "ae", "sa", "il", "tr", "br", "mx", "ar",
    "cl", "pe", "co.uk", "com.au", "law", "legal", "agency", "consulting",
    "solutions", "services", "group", "team", "pro", "expert", "clinic",
    "dental", "health", "care", "finance", "capital", "tax", "cpa", "app",
    "dev", "tech", "digital", "media", "design", "studio", "email", "site",
    "online", "world", "life", "today", "global", "company", "ltd", "llc",
    "inc", "plus", "one", "eu", "asia", "cc", "tv", "me", "ai", "xyz",
}

ENTITY_AT_RE = re.compile(r"&#0*64;|&#x0*40;|&commat;", re.I)

# --- phones -----------------------------------------------------------------
PHONE_RE = re.compile(
    r"(?<![\w.])"
    r"(\+?\d{1,3}[\s.\-]?)?"
    r"(\(?\d{2,4}\)?[\s.\-]?)"
    r"(\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{0,4})?)"
    r"(?:\s*(?:ext|x|extension)\.?\s*(\d{1,6}))?"
    r"(?![\w])",
    re.I,
)
TEL_HREF_RE = re.compile(r"^tel:(.+)$", re.I)

# Digit runs that are calendar dates or postal codes, not phone numbers.
# "2026-08-27" and "12345-6789" both survive a digits-only length check.
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ZIP_PLUS4_RE = re.compile(r"\b\d{5}-\d{4}\b")

# Strings that look like phone numbers but are not.
_NON_PHONE_CONTEXT = re.compile(
    r"(?:©|copyright|\bltd\b|\bllc\b|suite|ste\.|zip|postal|ein|tax id|vat|"
    r"reg(?:istration)? no|license|licence|\bnpi\b|\bisbn\b|\bid\b\s*:)",
    re.I,
)

NAME_TOKEN = r"[A-Z][a-zA-Z'’\-]{1,24}"
NAME_RE = re.compile(
    rf"\b((?:{'|'.join(p.capitalize() for p in sorted(NAME_PREFIXES))})\.?\s+)?"
    rf"({NAME_TOKEN})\s+((?:{NAME_TOKEN}\.?\s+)?{NAME_TOKEN})\b"
)

TITLE_RE = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in sorted(JOB_TITLE_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.I,
)

ADDRESS_RE = re.compile(
    r"\b(\d{1,6}[A-Za-z]?\s+[A-Z][A-Za-z.\-]*(?:\s+[A-Z0-9][A-Za-z.\-]*){0,5}\s+"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct|"
    r"Plaza|Place|Pl|Parkway|Pkwy|Highway|Hwy|Way|Terrace|Circle|Cir|Square|Sq)\.?"
    r"(?:[,\s]+(?:Suite|Ste|Unit|Floor|Fl|#)\s*[A-Za-z0-9\-]+)?)",
    re.I,
)
US_CITY_STATE_ZIP_RE = re.compile(
    r"([A-Z][A-Za-z.\-]+(?:\s+[A-Z][A-Za-z.\-]+){0,3}),\s*"
    r"(A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|"
    r"N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])"
    r"\s+(\d{5}(?:-\d{4})?)\b"
)
POSTCODE_UK_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b")


@dataclass(slots=True)
class EmailHit:
    email: str
    method: ExtractionMethod
    context: str = ""
    node: object | None = None          # selectolax Node, when available
    email_type: EmailType = EmailType.UNKNOWN


@dataclass(slots=True)
class PersonCandidate:
    full_name: str = ""
    first_name: str = ""
    last_name: str = ""
    job_title: str = ""
    email: str = ""
    phone: str = ""
    profile_url: str = ""
    linkedin_url: str = ""
    description: str = ""
    confidence: int = 0
    association: str = ""               # how name<->email was linked
    extraction_method: ExtractionMethod = ExtractionMethod.TEXT


@dataclass(slots=True)
class PageExtraction:
    """Everything of value found on one page."""

    url: str = ""
    emails: list[EmailHit] = field(default_factory=list)
    people: list[PersonCandidate] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    company_name: str = ""
    company_domain: str = ""
    website: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    postal_code: str = ""
    country: str = ""
    social: dict[str, str] = field(default_factory=dict)
    description: str = ""
    industry: str = ""
    has_protected_emails: bool = False
    page_kind: str = ""                 # contact / team / about / other


# ---------------------------------------------------------------------------
# Emails
# ---------------------------------------------------------------------------

def extract_emails(page: ParsedPage) -> list[EmailHit]:
    """Collect emails from every surface, de-duplicated, best method wins."""
    hits: dict[str, EmailHit] = {}

    def add(email: str, method: ExtractionMethod, context: str = "", node=None) -> None:
        email = clean_email(email)
        if not email or not is_valid_email(email):
            return
        key = email.lower()
        existing = hits.get(key)
        if existing is None:
            hits[key] = EmailHit(
                email=key,
                method=method,
                context=collapse_whitespace(context)[:400],
                node=node,
                email_type=classify_email_type(key),
            )
        else:
            if _method_rank(method) > _method_rank(existing.method):
                existing.method = method
                if node is not None:
                    existing.node = node
            if not existing.context and context:
                existing.context = collapse_whitespace(context)[:400]
            if existing.node is None and node is not None:
                existing.node = node

    # 1. mailto: links - the highest-confidence source.
    for node in page.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            raw = href[7:].split("?", 1)[0]
            for part in re.split(r"[;,]", unquote(raw)):
                add(part, ExtractionMethod.MAILTO, node_text(node, 200) or _container_text(node), node)

    # 2. Visible text.
    text = page.text
    for match in EMAIL_RE.finditer(text):
        add(match.group(0), ExtractionMethod.TEXT, _window(text, match.start(), match.end()))

    # 3. Attributes (data-email, value, content, aria-label, title...).
    for node in page.css("[data-email], [data-mail], [data-contact], [value], [content], [title], [aria-label], [alt], [data-href]"):
        for attr, value in node.attributes.items():
            if not value or "@" not in value:
                continue
            if attr == "href" and value.lower().startswith("mailto:"):
                continue
            for match in EMAIL_RE.finditer(html_lib.unescape(value)):
                add(match.group(0), ExtractionMethod.ATTRIBUTE, node_text(node, 200) or _container_text(node), node)

    # 4. HTML entity encoded "@" (&#64;) in the raw markup.
    if ENTITY_AT_RE.search(page.body_html):
        decoded = html_lib.unescape(ENTITY_AT_RE.sub("@", page.body_html))
        stripped = re.sub(r"(?s)<[^>]+>", " ", decoded)
        for match in EMAIL_RE.finditer(stripped):
            add(match.group(0), ExtractionMethod.TEXT, _window(stripped, match.start(), match.end()))

    # 5. Human-readable obfuscation: "john [at] example [dot] com".
    for match in OBFUSCATED_EMAIL_RE.finditer(text):
        raw = match.group(0)
        if not OBFUSCATION_MARKER_RE.search(raw):
            continue
        candidate = deobfuscate_email(raw)
        if candidate and _plausible_obfuscated(candidate):
            add(candidate, ExtractionMethod.OBFUSCATED_TEXT, _window(text, match.start(), match.end()))

    # 6. JSON-LD and microdata.
    for block in page.json_ld:
        for email in _emails_from_structured(block):
            add(email, ExtractionMethod.JSON_LD, _structured_context(block))
    for item in extract_microdata(page.tree):
        for email in _emails_from_structured(item):
            add(email, ExtractionMethod.MICRODATA, _structured_context(item))

    # 7. Meta tags.
    for node in page.css("meta[content]"):
        content = node.attributes.get("content") or ""
        if "@" in content:
            for match in EMAIL_RE.finditer(html_lib.unescape(content)):
                add(match.group(0), ExtractionMethod.META, content[:200])

    return list(hits.values())


def _method_rank(method: ExtractionMethod) -> int:
    return {
        ExtractionMethod.MAILTO: 6,
        ExtractionMethod.JSON_LD: 5,
        ExtractionMethod.MICRODATA: 5,
        ExtractionMethod.ATTRIBUTE: 4,
        ExtractionMethod.TEXT: 3,
        ExtractionMethod.OBFUSCATED_TEXT: 2,
        ExtractionMethod.META: 2,
        ExtractionMethod.INFERRED: 0,
    }.get(method, 1)


def clean_email(value: str) -> str:
    if not value:
        return ""
    value = html_lib.unescape(unquote(value.strip()))
    value = value.strip().strip("<>\"'()[]{},;:")
    value = value.split("?")[0].strip()
    # Strip a leading "mailto:" that survived and trailing punctuation.
    value = re.sub(r"^mailto:", "", value, flags=re.I)
    value = value.rstrip(".,;:)]}>’'\"")
    value = value.replace(" ", "")
    match = EMAIL_RE.search(value)
    return match.group(0).lower() if match else ""


def deobfuscate_email(raw: str) -> str:
    """Turn 'john [at] example [dot] com' into 'john@example.com'."""
    if not raw:
        return ""
    value = html_lib.unescape(raw)
    value = re.sub(r"\s*(?:\[|\(|\{)\s*at\s*(?:\]|\)|\})\s*", "@", value, flags=re.I)
    value = re.sub(r"\s*(?:\[|\(|\{)\s*dot\s*(?:\]|\)|\})\s*", ".", value, flags=re.I)
    value = re.sub(r"\s+at\s+", "@", value, flags=re.I)
    value = re.sub(r"\s+dot\s+", ".", value, flags=re.I)
    value = re.sub(r"\s*(?:\[|\(|\{)\s*@\s*(?:\]|\)|\})\s*", "@", value)
    value = re.sub(r"\s*(?:\[|\(|\{)\s*\.\s*(?:\]|\)|\})\s*", ".", value)
    value = value.replace(" ", "")
    return clean_email(value)


def _plausible_obfuscated(email: str) -> bool:
    """Guard the lowest-confidence extraction path against prose false positives."""
    domain = email.rsplit("@", 1)[-1].lower()
    tld = domain.rsplit(".", 1)[-1]
    last_two = ".".join(domain.split(".")[-2:])
    return tld in COMMON_TLDS or last_two in COMMON_TLDS


def _emails_from_structured(block, depth: int = 0) -> list[str]:
    """Pull email values out of a JSON-LD / microdata dict."""
    if depth > 5:
        return []
    found: list[str] = []
    if isinstance(block, dict):
        for key, value in block.items():
            lowered = str(key).lower()
            if "email" in lowered and isinstance(value, str):
                found.append(value)
            elif isinstance(value, (dict, list)):
                found.extend(_emails_from_structured(value, depth + 1))
            elif isinstance(value, str) and "@" in value and lowered in ("contactpoint", "url", "sameas"):
                for match in EMAIL_RE.finditer(value):
                    found.append(match.group(0))
    elif isinstance(block, list):
        for item in block:
            found.extend(_emails_from_structured(item, depth + 1))
    return found


def _structured_context(block: dict) -> str:
    parts = []
    for key in ("name", "jobTitle", "worksFor", "legalName", "description"):
        value = block.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict) and isinstance(value.get("name"), str):
            parts.append(value["name"])
    return " ".join(parts)[:400]


def _window(text: str, start: int, end: int, radius: int = 160) -> str:
    return text[max(0, start - radius) : min(len(text), end + radius)]


def _container_text(node, limit: int = 400) -> str:
    parent = getattr(node, "parent", None)
    hops = 0
    while parent is not None and hops < 3:
        text = node_text(parent, limit * 2)
        if len(text) > 25:
            return text[:limit]
        parent = getattr(parent, "parent", None)
        hops += 1
    return ""


# ---------------------------------------------------------------------------
# Phones
# ---------------------------------------------------------------------------

def extract_phones(page: ParsedPage, limit: int = 40) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        normalized = normalize_phone(value)
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        found.append(normalized)

    # tel: links first - unambiguous.
    for node in page.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        match = TEL_HREF_RE.match(href)
        if match:
            add(unquote(match.group(1)))

    for block in page.json_ld:
        for key in ("telephone", "phone", "faxNumber"):
            value = block.get(key) if isinstance(block, dict) else None
            if isinstance(value, str):
                add(value)

    text = page.text
    for match in PHONE_RE.finditer(text):
        raw = match.group(0)
        context = _window(text, match.start(), match.end(), 60)
        if _NON_PHONE_CONTEXT.search(context) and not re.search(r"(?:tel|phone|call|mobile|cell|fax)", context, re.I):
            continue
        add(raw)
        if len(found) >= limit:
            break

    return found[:limit]


def normalize_phone(raw: str) -> str:
    """Keep digits and a leading +, then sanity-check the length."""
    if not raw:
        return ""
    raw = html_lib.unescape(raw).strip()
    extension = ""
    ext_match = re.search(r"(?:ext|x|extension)\.?\s*(\d{1,6})\s*$", raw, re.I)
    if ext_match:
        extension = ext_match.group(1)
        raw = raw[: ext_match.start()]

    has_plus = raw.strip().startswith("+")
    stripped = raw.strip(" \t\r\n.,;:")
    # An ISO date ("2026-08-27") or a ZIP+4 ("12345-6789") is exactly the
    # shape the phone regex likes, so reject on the raw form before the
    # hyphens are lost to digit-stripping.
    if _ISO_DATE_RE.fullmatch(stripped) or _ZIP_PLUS4_RE.fullmatch(stripped):
        return ""
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    # Reject years, zips, ids and absurd lengths.
    if len(digits) < 7 or len(digits) > 15:
        return ""
    if len(set(digits)) <= 1:
        return ""
    if re.fullmatch(r"(?:19|20)\d{2}", digits):
        return ""
    # Eight digits reading as a plausible YYYYMMDD ("20260827") are a date
    # whose separators were already stripped, not a phone number.
    if len(digits) == 8 and re.fullmatch(r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])", digits):
        return ""

    if has_plus:
        value = "+" + digits
    elif len(digits) == 10:
        value = f"({digits[0:3]}) {digits[3:6]}-{digits[6:]}"
    elif len(digits) == 11 and digits.startswith("1"):
        value = f"+1 ({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    else:
        value = digits
    if extension:
        value = f"{value} ext. {extension}"
    return value


# ---------------------------------------------------------------------------
# Names and titles
# ---------------------------------------------------------------------------

def looks_like_person_name(value: str) -> bool:
    if not value:
        return False
    value = collapse_whitespace(value)
    if len(value) < 4 or len(value) > 60:
        return False
    if "@" in value or any(ch.isdigit() for ch in value):
        return False
    # "Senior Associate Attorney" is a title, not a name. Suffixes like "Esq"
    # are legitimate parts of a name, so only reject non-suffix title words.
    title_hit = TITLE_RE.search(value)
    if title_hit and title_hit.group(0).strip(".").lower() not in NAME_SUFFIXES:
        return False
    # Firm and practice-area labels read as two capitalised words but are not
    # people: "Babst Calland", "Estates Trusts", "Focus COVID".
    if re.search(
        r"\b(llp|llc|pllc|pc|ltd|inc|law|legal|firm|group|associates|partners|"
        r"estates?|trusts?|injury|defense|defence|litigation|practice|services|"
        r"solutions|holdings|ventures|capital|covid)\b",
        value,
        re.I,
    ):
        return False
    # Shouty labels are not names - but ALL-CAPS staff directories publish
    # real people that way ("JOHN SMITH"). Re-check the title-cased form, so
    # a genuine name survives while acronyms and labels still fail on the
    # stopword/label checks above and below.
    if any(len(t) > 1 and t.isupper() for t in value.split()):
        titled = value.title()
        return titled != value and looks_like_person_name(titled)
    tokens = [t for t in re.split(r"\s+", value) if t]
    if not 2 <= len(tokens) <= 4:
        return False
    meaningful = 0
    for token in tokens:
        bare = token.strip(".,'’-").lower()
        if not bare:
            return False
        if bare in NAME_PREFIXES or bare in NAME_SUFFIXES:
            continue
        if bare in NAME_STOPWORDS:
            return False
        # Unicode-aware: "José", "Müller" and "Nguyễn" are names too, so the
        # test is "letters, plus name punctuation", not [a-z].
        if not (bare[0].isalpha() and all(ch.isalpha() or ch in "'’-" for ch in bare)):
            return False
        if not token[0].isupper():
            return False
        meaningful += 1
    return meaningful >= 2


def split_name(full_name: str) -> tuple[str, str]:
    """(first, last) with prefixes/suffixes removed."""
    tokens = [t.strip(",") for t in collapse_whitespace(full_name).split() if t.strip(",")]
    cleaned = []
    for token in tokens:
        bare = token.strip(".,'’-").lower()
        if bare in NAME_PREFIXES or bare in NAME_SUFFIXES:
            continue
        cleaned.append(token.strip(".,"))
    if not cleaned:
        return "", ""
    if len(cleaned) == 1:
        return cleaned[0], ""
    return cleaned[0], cleaned[-1]


def find_name_in_text(text: str) -> str:
    for match in NAME_RE.finditer(text or ""):
        candidate = collapse_whitespace(f"{match.group(2)} {match.group(3)}")
        if looks_like_person_name(candidate):
            return candidate
    return ""


def find_title_in_text(text: str, max_len: int = 90) -> str:
    """Return the job-title-looking phrase from a block of text."""
    if not text:
        return ""
    for line in re.split(r"[\n|•·•]+|(?<=[a-z])\s{2,}", text):
        line = collapse_whitespace(line)
        if not line or len(line) > max_len:
            continue
        if TITLE_RE.search(line):
            # A whole sentence is a description, not a title.
            if line.count(".") > 1 or len(line.split()) > 9:
                continue
            return line.strip(" -–—,|")
    match = TITLE_RE.search(text)
    if match:
        start = max(0, match.start() - 30)
        snippet = collapse_whitespace(text[start : match.end() + 30])
        words = snippet.split()
        if len(words) <= 10:
            return snippet
        return collapse_whitespace(match.group(0))
    return ""


def name_matches_email(full_name: str, email: str) -> bool:
    """True when the email local part actually spells out the name."""
    if not full_name or not email or "@" not in email:
        return False
    first, last = split_name(full_name)
    if not first:
        return False
    local = re.sub(r"[^a-z]", "", email.split("@", 1)[0].lower())
    first_l, last_l = first.lower(), last.lower()
    if not local:
        return False
    if last_l:
        combos = {
            first_l + last_l, last_l + first_l,
            first_l[0] + last_l, last_l + first_l[0],
            first_l + last_l[0], first_l,
        }
        if local in combos:
            return True
        if local.startswith(first_l) and local.endswith(last_l):
            return True
    return local == first_l and len(first_l) >= 4


def name_conflicts_with_email(full_name: str, email: str) -> bool:
    """True when the local part names a person, and it is not this one.

    A ``first.last`` local part is the address owner's own statement of who
    they are. When a nearby name contradicts it, the DOM boundary we used is
    wrong - a dense staff directory puts several people in one block, and
    trusting the block attaches the first person's name to everybody else's
    address. Publishing a real email under the wrong person's name is worse
    than publishing it with no name at all.

    Returns False when the local part spells nothing (``info@``, ``jsmith@``),
    so ordinary card extraction is unaffected.
    """
    spelled = derive_name_from_email(email)
    if not spelled or not full_name:
        return False
    return not name_matches_email(full_name, email)


def derive_name_from_email(email: str) -> str:
    """Best-effort name from a first.last local part. Used only as a weak hint."""
    if not email or "@" not in email:
        return ""
    local = email.split("@", 1)[0]
    if not re.fullmatch(r"[a-zA-Z]+[._\-][a-zA-Z]+", local):
        return ""
    parts = re.split(r"[._\-]", local)
    if len(parts) != 2 or any(len(p) < 2 for p in parts):
        return ""
    candidate = f"{parts[0].capitalize()} {parts[1].capitalize()}"
    return candidate if looks_like_person_name(candidate) else ""


# ---------------------------------------------------------------------------
# People extraction (name <-> email association)
# ---------------------------------------------------------------------------

def extract_people(page: ParsedPage, emails: list[EmailHit]) -> list[PersonCandidate]:
    """Associate names/titles with emails using DOM proximity.

    Strategy, strongest evidence first:
      1. JSON-LD Person objects with an email.
      2. Card containers holding exactly one email.
      3. The email's own container/paragraph.
      4. Local part spelling the name (verified against names on the page).
    """
    people: list[PersonCandidate] = []
    claimed: set[str] = set()

    # 1. Structured data.
    for person in _people_from_json_ld(page):
        if person.email and person.email in claimed:
            continue
        if person.email:
            claimed.add(person.email)
        people.append(person)

    # 2. Cards.
    email_by_key = {hit.email: hit for hit in emails}
    for card in page.cards():
        card_text = node_text(card, 2500)
        if not card_text:
            continue
        card_emails = _emails_in_node(card, email_by_key)
        if len(card_emails) != 1:
            continue
        email = card_emails[0]
        if email in claimed:
            continue
        name = _name_from_card(card, card_text)
        if not name or name_conflicts_with_email(name, email):
            # The card holds one address but names a different person, so the
            # card is not this person's card. Fall through to the per-email
            # logic, which can still read the name out of the local part.
            continue
        title = _title_from_card(card, name) or find_title_in_text(_text_after_name(card_text, name))
        claimed.add(email)
        people.append(
            PersonCandidate(
                full_name=name,
                first_name=split_name(name)[0],
                last_name=split_name(name)[1],
                job_title=title,
                email=email,
                phone=_phone_in_text(card_text),
                profile_url=_profile_link_in_node(card, page.url),
                linkedin_url=_social_in_node(card, "linkedin_url"),
                description=card_text[:400],
                confidence=85 if title else 75,
                association="card",
                extraction_method=email_by_key[email].method if email in email_by_key else ExtractionMethod.TEXT,
            )
        )

    # Names published anywhere on this page, used as the corroboration set for
    # local parts like "alawee@" that no container links to a person.
    page_names = _page_person_names(page)

    # 3 & 4. Per-email fallbacks.
    for hit in emails:
        if hit.email in claimed:
            continue
        name, association, confidence = _name_for_email(page, hit, page_names)
        if not name:
            continue
        title = find_title_in_text(hit.context)
        claimed.add(hit.email)
        first, last = split_name(name)
        people.append(
            PersonCandidate(
                full_name=name,
                first_name=first,
                last_name=last,
                job_title=title,
                email=hit.email,
                phone=_phone_in_text(hit.context),
                description=hit.context[:400],
                confidence=confidence,
                association=association,
                extraction_method=hit.method,
            )
        )

    return people


def _emails_in_node(node: Node, known: dict[str, EmailHit]) -> list[str]:
    """Emails that physically appear inside this DOM node."""
    found: set[str] = set()
    text = node_text(node, 4000)
    for match in EMAIL_RE.finditer(text):
        email = match.group(0).lower()
        if email in known:
            found.add(email)
    # Obfuscated addresses ("john [at] x.com") only match after decoding, and
    # missing them here would cost us the card-level name association.
    for match in OBFUSCATED_EMAIL_RE.finditer(text):
        if not OBFUSCATION_MARKER_RE.search(match.group(0)):
            continue
        email = deobfuscate_email(match.group(0))
        if email and email in known:
            found.add(email)
    try:
        for link in node.css("a[href]"):
            href = (link.attributes.get("href") or "").lower()
            if href.startswith("mailto:"):
                email = clean_email(href[7:])
                if email in known:
                    found.add(email)
        for descendant in node.css("[data-email], [content], [value]"):
            for value in descendant.attributes.values():
                if value and "@" in value:
                    for match in EMAIL_RE.finditer(value):
                        email = match.group(0).lower()
                        if email in known:
                            found.add(email)
    except Exception:
        pass
    return sorted(found)


def _name_from_card(card: Node, card_text: str) -> str:
    """The person's name inside a card: headings and name-ish classes first."""
    for selector in (
        "[itemprop='name']", "h1", "h2", "h3", "h4", "h5",
        ".name", ".fn", ".person-name", ".team-member-name", ".member-name",
        ".attorney-name", ".staff-name", ".profile-name", "[class*='name']",
        "strong", "b", "a",
    ):
        for node in _css(card, selector):
            candidate = collapse_whitespace(node_text(node, 120))
            candidate = re.split(r"[,|·•–—]", candidate)[0].strip()
            if looks_like_person_name(candidate):
                return candidate
    return find_name_in_text(card_text)


TITLE_SELECTORS = (
    "[itemprop='jobTitle']", ".title", ".job-title", ".jobtitle", ".position",
    ".role", ".designation", ".member-title", ".team-member-title",
    ".attorney-title", ".staff-title", ".profile-title", ".subtitle",
    "[class*='title']", "[class*='position']", "[class*='role']",
    "h4", "h5", "h6", "em", "small",
)


def _title_from_card(card: Node, name: str = "") -> str:
    """The job title inside a card, preferring dedicated title elements.

    Reading titles from the DOM instead of the card's flattened text avoids
    swallowing everything that follows the name.
    """
    for selector in TITLE_SELECTORS:
        for node in _css(card, selector):
            candidate = collapse_whitespace(node_text(node, 160))
            if not candidate or (name and candidate == name):
                continue
            candidate = re.split(r"\s*[|•·]\s*", candidate)[0].strip(" -–—,|")
            if not candidate or len(candidate) > 90 or len(candidate.split()) > 9:
                continue
            if "@" in candidate or looks_like_person_name(candidate):
                continue
            if TITLE_RE.search(candidate):
                return candidate
    return ""


def _text_after_name(text: str, name: str) -> str:
    index = text.find(name)
    if index < 0:
        return text
    return text[index + len(name) : index + len(name) + 200]


def _page_person_names(page: ParsedPage) -> list[str]:
    """Every plausible person name published on the page, de-duplicated."""
    names: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        candidate = collapse_whitespace(re.split(r"[,|·•–—(]", value)[0]).strip()
        if not looks_like_person_name(candidate):
            return
        key = candidate.lower()
        if key not in seen:
            seen.add(key)
            names.append(candidate)

    for selector in (
        "h1", "h2", "h3", "h4", "h5", "[itemprop='name']", ".name", ".fn",
        ".person-name", ".team-member-name", ".member-name", ".attorney-name",
        ".staff-name", ".profile-name", "[class*='name']", "strong", "b",
        "a", "td", "li",
    ):
        for node in page.css(selector):
            text = node_text(node, 120)
            if text and len(text) <= 80:
                add(text)
    return names[:400]


def _name_from_page_names(email: str, page_names: list[str]) -> str:
    """Match a local part against names on the page - but only when unambiguous.

    'alawee@firm.com' resolves to 'Anna Lawee' when she is the only person on
    the page whose name the local part spells out. Two candidates means we
    cannot tell them apart, so we return nothing rather than guess.
    """
    matches = [name for name in page_names if name_matches_email(name, email)]
    unique = {m.lower(): m for m in matches}
    if len(unique) == 1:
        return next(iter(unique.values()))
    return ""


def _name_for_email(
    page: ParsedPage, hit: EmailHit, page_names: list[str] | None = None
) -> tuple[str, str, int]:
    """Find a defensible name for one email. Returns (name, how, confidence)."""
    is_role = hit.email_type is EmailType.ROLE

    node = hit.node
    if node is not None:
        # A DOM container is a real association boundary, so a name found
        # inside it belongs to this email - unless the address is a role
        # mailbox, which by definition is not a person.
        # When the local part itself spells a person's name, it is the single
        # most reliable statement of who owns the address. Any nearby name that
        # contradicts it means the DOM boundary is wrong - on a dense A-Z staff
        # directory one block holds several people, and trusting the block
        # attached the first person's name to everybody else's address.
        def trustworthy(candidate: str) -> bool:
            return not name_conflicts_with_email(candidate, hit.email)

        container = _container_with_text(node)
        if container is not None and not is_role:
            text = node_text(container, 1200)
            name = _name_from_card(container, text)
            if name:
                if name_matches_email(name, hit.email):
                    return name, "container_and_local_part", 92
                # An arbitrary container is weaker evidence than a person card:
                # CMS headings ("Featured", section titles) live in containers
                # too. Require corroboration - a job title in the same block -
                # before claiming the name belongs to this address.
                if trustworthy(name) and (
                    _title_from_card(container, name) or find_title_in_text(text)
                ):
                    return name, "container_with_title", 70
        if not is_role:
            heading = _preceding_heading(node)
            if heading and looks_like_person_name(heading) and trustworthy(heading):
                return heading, "nearby_heading", 68

    # A plain-text context window is NOT an association boundary: the nearest
    # name in the page text may belong to a different person entirely. Only
    # accept it when the local part independently confirms the same name.
    if hit.context and not is_role:
        name = find_name_in_text(hit.context)
        if name and name_matches_email(name, hit.email):
            return name, "context_and_local_part", 88

    if is_role:
        return "", "", 0

    # The local part spells out exactly one name published on this page.
    matched = _name_from_page_names(hit.email, page_names or [])
    if matched:
        return matched, "local_part_matches_page_name", 80

    # Local part spells a name that also appears on the page.
    derived = derive_name_from_email(hit.email)
    if derived and derived.lower() in page.text.lower():
        return derived, "local_part_confirmed_on_page", 72
    if derived:
        return derived, "local_part", 45
    return "", "", 0


def _container_with_text(node, min_chars: int = 40, max_chars: int = 1500):
    parent = getattr(node, "parent", None)
    hops = 0
    while parent is not None and hops < 5:
        text = node_text(parent, max_chars * 2)
        if min_chars <= len(text) <= max_chars:
            return parent
        if len(text) > max_chars:
            return None
        parent = getattr(parent, "parent", None)
        hops += 1
    return None


def _preceding_heading(node) -> str:
    """Nearest heading text above this node."""
    current = node
    hops = 0
    while current is not None and hops < 6:
        prev = getattr(current, "prev", None)
        while prev is not None:
            tag = getattr(prev, "tag", "")
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"):
                text = collapse_whitespace(node_text(prev, 120))
                if text:
                    return text
            prev = getattr(prev, "prev", None)
        current = getattr(current, "parent", None)
        hops += 1
    return ""


def _css(node: Node, selector: str) -> list[Node]:
    try:
        return node.css(selector)
    except Exception:
        return []


def _phone_in_text(text: str) -> str:
    for match in PHONE_RE.finditer(text or ""):
        normalized = normalize_phone(match.group(0))
        if normalized:
            return normalized
    return ""


def _profile_link_in_node(card: Node, base_url: str) -> str:
    from .links import normalize_url

    for link in _css(card, "a[href]"):
        href = (link.attributes.get("href") or "").strip()
        if not href or href.lower().startswith(("mailto:", "tel:", "#", "javascript:")):
            continue
        url = normalize_url(href, base_url)
        if url and registrable_domain(url) not in SOCIAL_DOMAINS:
            return url
    return ""


def _social_in_node(card: Node, field_name: str) -> str:
    for link in _css(card, "a[href]"):
        href = (link.attributes.get("href") or "").strip()
        if not href.lower().startswith("http"):
            continue
        if SOCIAL_DOMAINS.get(registrable_domain(href)) == field_name:
            return href
    return ""


def _people_from_json_ld(page: ParsedPage) -> list[PersonCandidate]:
    people: list[PersonCandidate] = []
    for block in page.json_ld:
        if not isinstance(block, dict):
            continue
        types = block.get("@type")
        types = [types] if isinstance(types, str) else (types or [])
        if not any(str(t).lower() == "person" for t in types):
            continue
        name = collapse_whitespace(str(block.get("name") or ""))
        if not looks_like_person_name(name):
            continue
        email = clean_email(str(block.get("email") or ""))
        if email and not is_valid_email(email):
            email = ""
        job_title = block.get("jobTitle") or block.get("hasOccupation") or ""
        if isinstance(job_title, dict):
            job_title = job_title.get("name") or job_title.get("title") or ""
        first, last = split_name(name)
        same_as = block.get("sameAs") or []
        if isinstance(same_as, str):
            same_as = [same_as]
        linkedin = next(
            (u for u in same_as if isinstance(u, str) and SOCIAL_DOMAINS.get(registrable_domain(u)) == "linkedin_url"),
            "",
        )
        people.append(
            PersonCandidate(
                full_name=name,
                first_name=first,
                last_name=last,
                job_title=collapse_whitespace(str(job_title))[:120],
                email=email,
                phone=normalize_phone(str(block.get("telephone") or "")),
                profile_url=str(block.get("url") or "")[:500],
                linkedin_url=linkedin,
                description=collapse_whitespace(str(block.get("description") or ""))[:400],
                confidence=95 if email else 60,
                association="json_ld",
                extraction_method=ExtractionMethod.JSON_LD,
            )
        )
    return people


# ---------------------------------------------------------------------------
# Company identity, address, socials
# ---------------------------------------------------------------------------

def extract_company(page: ParsedPage) -> dict:
    """Company name / description / industry from structured data and meta."""
    out = {"company_name": "", "description": "", "industry": "", "website": ""}

    for block in page.json_ld:
        if not isinstance(block, dict):
            continue
        types = block.get("@type")
        types = [types] if isinstance(types, str) else (types or [])
        lowered = {str(t).lower() for t in types}
        if lowered & {
            "organization", "localbusiness", "corporation", "legalservice",
            "professionalservice", "medicalorganization", "store", "ngo",
            "educationalorganization", "realestateagent", "accountingservice",
            "attorney", "dentist", "physician", "homeandconstructionbusiness",
        }:
            name = block.get("legalName") or block.get("name")
            if isinstance(name, str) and name.strip() and not out["company_name"]:
                out["company_name"] = collapse_whitespace(name)[:200]
            desc = block.get("description")
            if isinstance(desc, str) and not out["description"]:
                out["description"] = collapse_whitespace(desc)[:600]
            url = block.get("url")
            if isinstance(url, str) and not out["website"]:
                out["website"] = url.strip()[:500]
            for key in ("knowsAbout", "industry", "naics", "additionalType"):
                value = block.get(key)
                if isinstance(value, str) and not out["industry"]:
                    out["industry"] = collapse_whitespace(value)[:120]
            if lowered & {"legalservice", "attorney"} and not out["industry"]:
                out["industry"] = "Legal Services"

    meta = page.meta
    if not out["company_name"]:
        out["company_name"] = _company_name_from_meta(page)
    if not out["description"]:
        out["description"] = meta.description[:600]
    return out


def _company_name_from_meta(page: ParsedPage) -> str:
    meta = page.meta
    if meta.og_site_name:
        return collapse_whitespace(meta.og_site_name)[:200]

    # Site titles are typically "Page Name | Company Name". A company name is
    # short; a long segment is a tagline ("Court filing integration for modern
    # law firms"), not a name, so length gates every branch here.
    title = meta.title
    if title:
        parts = re.split(r"\s*[|–—·•]\s*|\s+-\s+", title)
        parts = [collapse_whitespace(p) for p in parts if collapse_whitespace(p)]
        # Six words is a generous ceiling for a real company name and excludes
        # taglines like "Court filing integration for modern law firms".
        namelike = [
            p for p in parts
            if len(p) <= 55
            and len(p.split()) <= 6
            and not re.search(r"\b(for|with|your|our|that|helps?|built|made)\b", p, re.I)
        ]
        if namelike:
            # Prefer a segment that names an organisation.
            for part in reversed(namelike):
                if re.search(
                    r"\b(law|llp|llc|inc|ltd|limited|group|firm|associates|partners|"
                    r"pllc|pc|co|company|corp|solutions|services|agency|studio|"
                    r"clinic|center|centre|association|society|institute|council|"
                    r"foundation|software|bank|insurance)\b",
                    part,
                    re.I,
                ):
                    return part[:200]
            return namelike[-1][:200]

    domain = registrable_domain(page.url)
    if domain:
        base = domain.split(".")[0].replace("-", " ")
        return base.title()[:200]
    return ""


def extract_address(page: ParsedPage) -> dict:
    out = {"address": "", "city": "", "state": "", "postal_code": "", "country": ""}

    for block in page.json_ld:
        if not isinstance(block, dict):
            continue
        addr = block.get("address")
        if isinstance(addr, dict):
            street = addr.get("streetAddress")
            if isinstance(street, str) and not out["address"]:
                out["address"] = collapse_whitespace(street)[:300]
            for key, field_name in (
                ("addressLocality", "city"),
                ("addressRegion", "state"),
                ("postalCode", "postal_code"),
                ("addressCountry", "country"),
            ):
                value = addr.get(key)
                if isinstance(value, dict):
                    value = value.get("name")
                if isinstance(value, str) and value.strip() and not out[field_name]:
                    out[field_name] = collapse_whitespace(value)[:120]

    if not out["address"] or not out["city"]:
        text = page.text[:20000]
        if not out["address"]:
            match = ADDRESS_RE.search(text)
            if match:
                out["address"] = collapse_whitespace(match.group(1))[:300]
        match = US_CITY_STATE_ZIP_RE.search(text)
        if match:
            out["city"] = out["city"] or match.group(1)[:120]
            out["state"] = out["state"] or match.group(2)
            out["postal_code"] = out["postal_code"] or match.group(3)
            out["country"] = out["country"] or "US"
        elif not out["postal_code"]:
            uk = POSTCODE_UK_RE.search(text)
            if uk:
                out["postal_code"] = uk.group(1)
                out["country"] = out["country"] or "GB"
    return out


def extract_social(page: ParsedPage) -> dict[str, str]:
    social: dict[str, str] = {}
    for node in page.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if not href.lower().startswith("http"):
            continue
        field_name = SOCIAL_DOMAINS.get(registrable_domain(href))
        if not field_name or field_name in social:
            continue
        path = urlsplit(href).path.strip("/")
        # Skip bare share/intent links.
        if not path or path.lower() in ("sharer", "share", "intent", "sharer.php", "share.php"):
            continue
        if "sharer" in href or "share?" in href or "/intent/" in href:
            continue
        social[field_name] = href[:500]

    for block in page.json_ld:
        if not isinstance(block, dict):
            continue
        same_as = block.get("sameAs")
        if isinstance(same_as, str):
            same_as = [same_as]
        for url in same_as or []:
            if not isinstance(url, str):
                continue
            field_name = SOCIAL_DOMAINS.get(registrable_domain(url))
            if field_name and field_name not in social:
                social[field_name] = url[:500]
    return social


def classify_page_kind(url: str, page: ParsedPage) -> str:
    from .links import classify_link
    from ..constants import LinkType

    heading = " ".join(page.meta.h1[:2])
    kind = classify_link(url, heading, same_domain=True)
    mapping = {
        LinkType.CONTACT: "contact",
        LinkType.TEAM: "team",
        LinkType.PEOPLE: "team",
        LinkType.ABOUT: "about",
        LinkType.PROFILE: "profile",
        LinkType.LOCATIONS: "locations",
    }
    return mapping.get(kind, "other")


def extract_page(page: ParsedPage, url: str = "") -> PageExtraction:
    """Run every extractor over one parsed page."""
    url = url or page.url
    emails = extract_emails(page)
    result = PageExtraction(
        url=url,
        emails=emails,
        people=extract_people(page, emails),
        phones=extract_phones(page),
        company_domain=registrable_domain(url),
        social=extract_social(page),
        page_kind=classify_page_kind(url, page),
    )
    company = extract_company(page)
    result.company_name = company["company_name"]
    result.description = company["description"]
    result.industry = company["industry"]
    result.website = company["website"] or (f"https://{result.company_domain}" if result.company_domain else "")

    address = extract_address(page)
    result.address = address["address"]
    result.city = address["city"]
    result.state = address["state"]
    result.postal_code = address["postal_code"]
    result.country = address["country"]

    # Cloudflare-style email protection: report it, do not defeat it.
    if "/cdn-cgi/l/email-protection" in page.body_html or "data-cfemail" in page.body_html:
        result.has_protected_emails = True
    return result
