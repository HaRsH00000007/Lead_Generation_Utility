"""MX verification with a TTL cache.

A syntactically valid address whose domain publishes no MX record cannot
receive mail. This is the cheapest real-world quality gate there is, and the
one an email platform applies anyway - so applying it here keeps junk out of
the deliverable. It is still not a deliverability guarantee (the mailbox may
not exist), and it is never used to *drop* a contact, only to label it.

Resolution uses the stdlib resolver via ``getaddrinfo`` as a fallback when no
DNS library is present; if ``dnspython`` is installed it is used for a true MX
lookup. Results are cached per domain for ``mx_cache_ttl_seconds``.
"""

from __future__ import annotations

import socket
import time

from .config import get_pipeline_settings

_cache: dict[str, tuple[float, bool]] = {}

try:  # pragma: no cover - import guard
    import dns.resolver  # type: ignore
    _HAVE_DNSPYTHON = True
except Exception:  # pragma: no cover
    _HAVE_DNSPYTHON = False


def verify_mx(domain: str) -> bool:
    """True if the domain can plausibly receive mail. Cached."""
    domain = (domain or "").strip().lower()
    if not domain or "." not in domain:
        return False
    ttl = get_pipeline_settings().mx_cache_ttl_seconds
    now = time.time()
    hit = _cache.get(domain)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    ok = _resolve_mx(domain)
    _cache[domain] = (now, ok)
    return ok


def _resolve_mx(domain: str) -> bool:
    if _HAVE_DNSPYTHON:  # pragma: no cover - needs the optional dep + network
        try:
            answers = dns.resolver.resolve(domain, "MX")
            return len(answers) > 0
        except Exception:
            # No MX record: fall through to the A-record check - many small
            # domains receive mail on their A record (implicit MX).
            pass
    try:
        socket.getaddrinfo(domain, None)
        return True
    except Exception:
        return False


def clear_mx_cache() -> None:
    _cache.clear()
