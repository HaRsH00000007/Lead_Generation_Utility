"""Two-step source hunter.

Step 1: fetch a candidate network/association homepage, find links whose text
or path looks like a member directory.
Step 2: fetch those pages and count distinct external hosts, which is a proxy
for "how many member firm websites does this page publish".

Everything goes through the normal Fetcher, so robots.txt is respected and a
site that says no is reported as blocked, never bypassed.
"""
from __future__ import annotations
import asyncio, re, sys
from urllib.parse import urljoin, urlparse
from app.config import settings
from app.scraper.fetcher import Fetcher

NOISE = re.compile(
    r"linkedin|twitter|facebook|instagram|youtube|google|x\.com|vimeo|apple\.com|"
    r"cloudflare|gstatic|jquery|bootstrap|fontawesome|w3\.org|schema\.org|typekit|"
    r"jsdelivr|gmpg|amazonaws|googleapis|cookiedatabase|wordpress|wp\.com|"
    r"adobe|microsoft|bing|yahoo|mailchimp|hubspot|vimeo|spotify|issuu", re.I)
WANT = re.compile(r"member|find[- _]?a|directory|our firms|firm|locations|offices|network|worldwide|global presence", re.I)

def firm_hosts(html: str, final_url: str) -> set[str]:
    root = urlparse(final_url).netloc.replace("www.", "").split(".")[0]
    out = set()
    for m in re.findall(r'href="(https?://[^"]+)"', html or ""):
        h = urlparse(m).netloc.replace("www.", "")
        if h and root not in h and not NOISE.search(h) and "." in h:
            out.add(h)
    return out

async def hunt(homes: list[str]) -> None:
    async with Fetcher(settings) as fetcher:
        async def candidates(home: str) -> list[str]:
            try:
                r = await fetcher.fetch(home)
            except Exception:
                return []
            if not r.html:
                return []
            host = urlparse(r.final_url).netloc
            found = []
            for href, text in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.{0,90}?)</a>', r.html, re.S):
                full = urljoin(r.final_url, href).split("#")[0]
                if urlparse(full).netloc != host:
                    continue
                label = re.sub(r"<[^>]+>|\s+", " ", text).strip()
                if WANT.search(label) or WANT.search(urlparse(full).path):
                    found.append(full)
            seen, out = set(), []
            for u in found:
                if u not in seen:
                    seen.add(u); out.append(u)
            return out[:8]

        async def score(url: str) -> tuple[str, str, int]:
            try:
                r = await fetcher.fetch(url)
            except Exception as exc:
                return url, f"EXC {type(exc).__name__}", 0
            if not r.html:
                return url, r.status.name, 0
            return url, r.status.name, len(firm_hosts(r.html, r.final_url))

        all_candidates = await asyncio.gather(*(candidates(h) for h in homes))
        flat = [u for group in all_candidates for u in group]
        print(f"{len(flat)} candidate directory pages from {len(homes)} sites\n", flush=True)
        rows = await asyncio.gather(*(score(u) for u in flat))
        for url, status, n in sorted(rows, key=lambda r: -r[2]):
            if True:
                print(f"{status:<16} firms~{n:<5} {url}")

if __name__ == "__main__":
    asyncio.run(hunt(sys.argv[1:]))
