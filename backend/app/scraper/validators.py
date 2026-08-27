"""URL, host and email validation.

Two jobs live here:

1. Deciding whether a URL is safe to fetch at all (SSRF guard). Only http/https
   are ever allowed, and by default we refuse to touch loopback, link-local,
   private or otherwise internal addresses.
2. Deciding whether an email string is a real, usable public address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

try:
    # PSL-backed registrable-domain lookup. Optional: the curated suffix list
    # below keeps domain normalisation working when the package is absent.
    from publicsuffix2 import get_sld as _psl_get_sld
except ImportError:  # pragma: no cover - exercised via the fallback tests
    _psl_get_sld = None

from ..constants import (
    DISPOSABLE_EMAIL_DOMAINS,
    FREE_EMAIL_PROVIDERS,
    JUNK_EMAIL_DOMAINS,
    JUNK_EMAIL_LOCAL_PARTS,
    MULTI_PART_SUFFIXES,
    ROLE_LOCAL_PARTS,
    SHARED_HOSTING_SUFFIXES,
    EmailType,
)

ALLOWED_SCHEMES = {"http", "https"}

# Blocked outright regardless of DNS.
BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "broadcasthost", "metadata", "metadata.google.internal",
    "instance-data", "169.254.169.254",
}

BLOCKED_TLDS = {"local", "localdomain", "internal", "intranet", "corp", "home", "lan", "test", "example", "invalid", "onion"}

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+\-])"
    r"([A-Za-z0-9](?:[A-Za-z0-9._%+\-]{0,62}[A-Za-z0-9])?)"
    r"@"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
    r"(?![A-Za-z0-9\-])"
)

# Asset filenames look exactly like emails once a responsive-image plugin has
# been at them: "logos-all@2x-1.png", "asset-3@300x-1-1024x951.webp". The old
# rule only caught the extension sitting immediately after "@2x", which is the
# one shape WordPress does *not* produce - it inserts a size suffix first.
#
# Three independent rules catch the family, so a new variant has to defeat all
# three. None of them can match a real address: no mail domain ends in .png,
# and no mail domain's first label is "2x-1".
ASSET_EXTENSIONS = {
    # images
    "png", "jpg", "jpeg", "jpe", "gif", "webp", "svg", "svgz", "avif", "ico",
    "bmp", "tif", "tiff", "heic", "heif",
    # documents and media that appear in asset paths
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "mp3", "mp4", "webm",
    "mov", "avi", "wav", "ogg",
    # web assets
    "css", "scss", "less", "js", "mjs", "cjs", "json", "xml", "map",
    "woff", "woff2", "ttf", "otf", "eot",
}

#: "logo@2x.png" - the extension straight after the density marker.
ASSET_LIKE_RE = re.compile(
    r"@\d+(?:x|px)[-_.]?.*\.(?:" + "|".join(sorted(ASSET_EXTENSIONS)) + r")$", re.I
)

#: A domain label that is a pixel-density or dimension marker rather than a
#: hostname: "2x", "2x-1", "300x-1-1024x951". Deliberately narrow - it must be
#: digits/x/separators throughout, so "2xtechnology.com" is untouched.
DENSITY_LABEL_RE = re.compile(r"^\d+(?:x|px)(?:[-_][0-9]+(?:x[0-9]+)?)*$", re.I)

#: The same marker followed by a cache-busting hash, which the pure-digits rule
#: above cannot match: "2x-1-rihhl73floifwpb4jcn9v". A hostname does not begin
#: with a pixel density, so requiring the separator keeps this off real domains.
DENSITY_PREFIX_RE = re.compile(r"^\d+(?:x|px)[-_]", re.I)

#: Image extensions that identify a filename wherever they appear in the
#: "domain": "group-574@2x-1-abc.png.bv" ends in a real ccTLD, but the label
#: before it is still .png. Images only - "js" and "json" are plausible
#: subdomain names, "png" and "webp" are not.
IMAGE_EXTENSIONS = frozenset({
    "png", "jpg", "jpeg", "jpe", "gif", "webp", "svg", "svgz", "avif", "ico",
    "bmp", "tif", "tiff", "heic", "heif",
})


class UrlValidationError(ValueError):
    """Raised when a user-supplied URL cannot be accepted."""


@dataclass(slots=True)
class ValidatedUrl:
    url: str
    scheme: str
    host: str
    port: int | None
    path: str


def normalize_input_url(raw: str) -> str:
    """Tidy a user-pasted URL: strip whitespace, add a scheme if missing."""
    if raw is None:
        raise UrlValidationError("No URL supplied.")
    url = raw.strip().strip('<>"\'')
    if not url:
        raise UrlValidationError("No URL supplied.")
    # Users routinely paste "example.com/foo".
    if "://" not in url:
        if url.startswith("//"):
            url = "https:" + url
        else:
            url = "https://" + url
    return url


def _validate_url_structure(raw: str, *, allow_private: bool) -> tuple[ValidatedUrl, bool]:
    """Every check that needs no network: scheme, hostname, port, literal IPs.

    Returns (validated, needs_dns): ``needs_dns`` is True when the host is a
    name whose resolved addresses still have to pass the SSRF guard.
    """
    url = normalize_input_url(raw)
    parts = urlsplit(url)

    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlValidationError(
            f"Scheme '{scheme or 'none'}' is not allowed. Only http:// and https:// URLs can be processed."
        )

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UrlValidationError("The URL has no hostname.")
    if any(c in host for c in " \t\r\n@"):
        raise UrlValidationError("The URL hostname is malformed.")

    if host in BLOCKED_HOSTNAMES:
        raise UrlValidationError(f"Access to '{host}' is blocked.")

    tld = host.rsplit(".", 1)[-1] if "." in host else host
    if tld in BLOCKED_TLDS and not allow_private:
        raise UrlValidationError(f"Internal hostname '{host}' is blocked.")
    if "." not in host and not allow_private:
        raise UrlValidationError(f"'{host}' is not a public hostname.")

    port = parts.port
    if port is not None and port not in (80, 443, 8080, 8443) and not allow_private:
        raise UrlValidationError(f"Port {port} is not allowed.")

    # Literal IP in the URL.
    literal_ip = _parse_ip(host)
    if literal_ip is not None:
        _assert_public_ip(literal_ip, host, allow_private=allow_private)

    validated = ValidatedUrl(url=url, scheme=scheme, host=host, port=port, path=parts.path or "/")
    return validated, literal_ip is None


def validate_url(raw: str, *, allow_private: bool = False, resolve_dns: bool = True) -> ValidatedUrl:
    """Validate a URL for fetching. Raises UrlValidationError when unsafe.

    ``resolve_dns`` performs a real DNS lookup and rejects hosts that resolve
    into private/reserved space. That is the actual SSRF guard - a public
    hostname can still point at 127.0.0.1.
    """
    validated, needs_dns = _validate_url_structure(raw, allow_private=allow_private)
    if needs_dns and resolve_dns and not allow_private:
        for ip in resolve_host(validated.host):
            _assert_public_ip(ip, validated.host, allow_private=allow_private)
    return validated


async def validate_url_async(
    raw: str,
    *,
    allow_private: bool = False,
    resolve_dns: bool = True,
    dns_cache_ttl: float = 0.0,
) -> ValidatedUrl:
    """:func:`validate_url` for async callers: identical checks, but DNS runs
    through the event loop's resolver instead of blocking it, and resolved
    addresses can be cached for ``dns_cache_ttl`` seconds (0 disables caching).

    The SSRF semantics are the same as the sync path: the resolved IP list is
    what gets checked, cached or not.
    """
    validated, needs_dns = _validate_url_structure(raw, allow_private=allow_private)
    if needs_dns and resolve_dns and not allow_private:
        for ip in await resolve_host_async(validated.host, cache_ttl=dns_cache_ttl):
            _assert_public_ip(ip, validated.host, allow_private=allow_private)
    return validated


def is_safe_url(raw: str, *, allow_private: bool = False, resolve_dns: bool = True) -> bool:
    try:
        validate_url(raw, allow_private=allow_private, resolve_dns=resolve_dns)
        return True
    except (UrlValidationError, ValueError):
        return False


def _parse_ip(host: str):
    candidate = host
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _assert_public_ip(ip, host: str, *, allow_private: bool) -> None:
    if allow_private:
        return
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise UrlValidationError(
            f"'{host}' resolves to a private or internal address ({ip}); refusing to fetch it."
        )


def resolve_host(host: str) -> list:
    """Resolve a hostname to IP objects. Empty list when resolution fails."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return []
    return _addrinfo_to_ips(infos)


def _addrinfo_to_ips(infos) -> list:
    out = []
    for info in infos:
        addr = info[4][0]
        try:
            out.append(ipaddress.ip_address(addr.split("%", 1)[0]))
        except ValueError:
            continue
    return out


#: A failed lookup is remembered only briefly: a transient resolver hiccup
#: must not blank the SSRF check's view of a host for the full success TTL.
DNS_FAILURE_TTL_SECONDS = 15.0

#: Bounds the cache so a very large run cannot grow it without limit.
_DNS_CACHE_MAX = 4096

#: host -> (expires_at_monotonic, resolved IPs). The IP list itself is cached
#: (never a pass/fail verdict) so every caller still checks real addresses.
_dns_cache: dict[str, tuple[float, list]] = {}


def clear_dns_cache() -> None:
    _dns_cache.clear()


async def resolve_host_async(host: str, *, cache_ttl: float = 0.0) -> list:
    """Async :func:`resolve_host` with an optional per-host TTL cache.

    Runs through ``loop.getaddrinfo`` so a slow resolver never blocks the
    event loop. ``cache_ttl`` <= 0 disables caching entirely.
    """
    now = time.monotonic()
    if cache_ttl > 0:
        cached = _dns_cache.get(host)
        if cached is not None and cached[0] > now:
            return list(cached[1])
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        ips = _addrinfo_to_ips(infos)
    except OSError:
        ips = []
    if cache_ttl > 0:
        if len(_dns_cache) >= _DNS_CACHE_MAX:
            for key in [k for k, (expires, _) in _dns_cache.items() if expires <= now]:
                _dns_cache.pop(key, None)
            if len(_dns_cache) >= _DNS_CACHE_MAX:
                _dns_cache.clear()
        ttl = cache_ttl if ips else min(cache_ttl, DNS_FAILURE_TTL_SECONDS)
        _dns_cache[host] = (now + ttl, ips)
    return ips


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------

def registrable_domain(host_or_url: str) -> str:
    """Reduce a host or URL to its registrable domain.

    www.example.co.uk -> example.co.uk
    https://blog.example.com/x -> example.com

    Shared hosting platforms keep one extra label because the registrable
    domain is not a company identity there (mycompany.wixsite.com).
    """
    if not host_or_url:
        return ""
    host = host_or_url.strip().lower()
    if "://" in host:
        # A malformed href (an unclosed "[" reads as a bad IPv6 literal) makes
        # urlsplit raise. A bad link is not a crawl failure, so it degrades to
        # "no registrable domain" rather than killing the page's extraction.
        try:
            host = urlsplit(host).hostname or ""
        except ValueError:
            return ""
    else:
        host = host.split("/", 1)[0]
        if "@" in host:
            host = host.rsplit("@", 1)[-1]
        host = host.split(":", 1)[0]
    host = host.strip().strip(".")
    if not host:
        return ""
    if _parse_ip(host) is not None:
        return host

    for shared in SHARED_HOSTING_SUFFIXES:
        if host == shared:
            return host
        if host.endswith("." + shared):
            label = host[: -len(shared) - 1].split(".")[-1]
            return f"{label}.{shared}"

    if _psl_get_sld is not None:
        try:
            sld = _psl_get_sld(host)
        except Exception:
            sld = None
        # get_sld collapses an unlisted TLD to just the TLD; the curated list
        # below handles that case rather than losing the company label.
        if sld and ("." in sld or "." not in host):
            return sld

    labels = host.split(".")
    if len(labels) <= 2:
        return host
    last_two = ".".join(labels[-2:])
    if last_two in MULTI_PART_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


def strip_www(host: str) -> str:
    host = (host or "").lower().strip().strip(".")
    while host.startswith("www.") or re.match(r"^www\d+\.", host):
        host = host.split(".", 1)[1]
    return host


def same_registrable_domain(a: str, b: str) -> bool:
    da, db = registrable_domain(a), registrable_domain(b)
    return bool(da) and da == db


# ---------------------------------------------------------------------------
# Email validation
# ---------------------------------------------------------------------------

def is_valid_email(email: str) -> bool:
    """Syntactic + sanity validation. Never does network verification."""
    if not email or len(email) > 254:
        return False
    email = email.strip()
    if email.count("@") != 1:
        return False
    if ASSET_LIKE_RE.search(email):
        return False
    local, _, domain = email.partition("@")
    if not local or not domain or len(local) > 64:
        return False
    if ".." in local or ".." in domain:
        return False
    if local.startswith(".") or local.endswith("."):
        return False
    if domain.startswith("-") or domain.endswith("-") or domain.startswith(".") or domain.endswith("."):
        return False
    if "." not in domain:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._%+\-]+", local):
        return False
    if not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24}", domain):
        return False
    tld = domain.rsplit(".", 1)[-1].lower()
    if tld in BLOCKED_TLDS or tld.isdigit():
        return False
    # An asset filename's "domain" is really the tail of a filename, so its
    # last label is a file extension. No mail domain ends in .png or .webp.
    if tld in ASSET_EXTENSIONS:
        return False
    # ...and its first label is the density/size marker the plugin inserted:
    # "logos-all@2x-1.png" -> domain "2x-1.png" -> first label "2x-1".
    first_label = domain.split(".", 1)[0]
    if DENSITY_LABEL_RE.match(first_label) or DENSITY_PREFIX_RE.match(first_label):
        return False
    # An image extension anywhere in the domain means a filename, even when a
    # real ccTLD follows it: "...-abc.png.bv".
    if any(label.lower() in IMAGE_EXTENSIONS for label in domain.split(".")):
        return False
    # A local part that is itself a filename ("hero.png@2x-1.jpg").
    if local.rsplit(".", 1)[-1].lower() in ASSET_EXTENSIONS and "." in local:
        return False
    # Common false positive: "user@2x" style asset refs, version strings and
    # filenames that survived the regex.
    if re.fullmatch(r"\d+x", local):
        return False
    if domain.lower() in JUNK_EMAIL_DOMAINS:
        return False
    # Asset filenames and cache-busted URLs leave hash-like labels behind,
    # e.g. chris@2x-d5c7cf5a6faf4a17ee39986eafde206.example. No real mail
    # domain has a 24+ character hexadecimal label.
    for label in domain.lower().split("."):
        stripped = label.lstrip("0123456789x-")
        if len(stripped) >= 24 and re.fullmatch(r"[0-9a-f]+", stripped):
            return False
    if local.lower() in JUNK_EMAIL_LOCAL_PARTS and domain.lower() in JUNK_EMAIL_DOMAINS:
        return False
    return True


def classify_email_type(email: str) -> EmailType:
    """PERSONAL_BUSINESS vs ROLE vs UNKNOWN."""
    if not email or "@" not in email:
        return EmailType.UNKNOWN
    local = email.split("@", 1)[0].lower()
    base = re.sub(r"[._\-+]", "", local)
    if local in ROLE_LOCAL_PARTS or base in ROLE_LOCAL_PARTS:
        return EmailType.ROLE
    # info.chicago@, sales-uk@, contact2@
    head = re.split(r"[._\-+]", local)[0]
    if head in ROLE_LOCAL_PARTS:
        return EmailType.ROLE
    stripped = re.sub(r"\d+$", "", base)
    if stripped in ROLE_LOCAL_PARTS:
        return EmailType.ROLE
    # first.last / flast / first_last patterns read as a person.
    if re.fullmatch(r"[a-z]+[._\-][a-z]+\d{0,3}", local):
        return EmailType.PERSONAL_BUSINESS
    if re.fullmatch(r"[a-z]{2,}", local) and len(local) >= 3:
        return EmailType.PERSONAL_BUSINESS
    if re.fullmatch(r"[a-z]+\d{1,3}", local):
        return EmailType.PERSONAL_BUSINESS
    return EmailType.UNKNOWN


def is_free_provider(email_or_domain: str) -> bool:
    domain = email_or_domain.split("@")[-1].lower().strip()
    return domain in FREE_EMAIL_PROVIDERS or registrable_domain(domain) in FREE_EMAIL_PROVIDERS


def is_disposable(email_or_domain: str) -> bool:
    domain = email_or_domain.split("@")[-1].lower().strip()
    return domain in DISPOSABLE_EMAIL_DOMAINS or registrable_domain(domain) in DISPOSABLE_EMAIL_DOMAINS
