"""URL, host and email validation.

Two jobs live here:

1. Deciding whether a URL is safe to fetch at all (SSRF guard). Only http/https
   are ever allowed, and by default we refuse to touch loopback, link-local,
   private or otherwise internal addresses.
2. Deciding whether an email string is a real, usable public address.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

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

# Image/asset filenames frequently look like emails after minification, e.g.
# "logo@2x.png". Reject those explicitly.
ASSET_LIKE_RE = re.compile(r"@\d+x\.(png|jpe?g|gif|webp|svg)$", re.I)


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


def validate_url(raw: str, *, allow_private: bool = False, resolve_dns: bool = True) -> ValidatedUrl:
    """Validate a URL for fetching. Raises UrlValidationError when unsafe.

    ``resolve_dns`` performs a real DNS lookup and rejects hosts that resolve
    into private/reserved space. That is the actual SSRF guard - a public
    hostname can still point at 127.0.0.1.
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
    elif resolve_dns and not allow_private:
        for ip in resolve_host(host):
            _assert_public_ip(ip, host, allow_private=allow_private)

    return ValidatedUrl(url=url, scheme=scheme, host=host, port=port, path=parts.path or "/")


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
    out = []
    for info in infos:
        addr = info[4][0]
        try:
            out.append(ipaddress.ip_address(addr.split("%", 1)[0]))
        except ValueError:
            continue
    return out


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
        host = urlsplit(host).hostname or ""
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
