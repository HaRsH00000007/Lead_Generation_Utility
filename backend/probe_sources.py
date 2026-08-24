"""Probe candidate directory URLs through the normal Fetcher.

Reports HTTP status, page size and a crude "does this look like a listing"
signal (count of distinct external company-ish links). Robots is respected, so
a DISALLOWED result here means the site says no and we leave it alone.
"""
from __future__ import annotations
import asyncio, re, sys, collections
from urllib.parse import urljoin, urlparse

from app.config import settings
from app.scraper.fetcher import Fetcher

CANDIDATES = [
    # Xero / Intuit / Sage partner directories
    "https://www.xero.com/us/advisors/accountants/",
    "https://proadvisor.intuit.com/app/accountant/search?region=US",
    "https://www.sage.com/en-us/accountants/",
    # General B2B directories with accounting categories
    "https://www.expertise.com/business/accountants/new-york",
    "https://upcity.com/accounting/",
    "https://www.designrush.com/agency/accounting",
    "https://www.manta.com/mb_45_ALL_000/accounting",
    "https://www.chamberofcommerce.com/united-states/new-york/new-york/accountant",
    "https://www.hotfrog.com/search/us/accountants",
    "https://www.cylex.us.com/accountants.html",
    "https://www.brownbook.net/search/accountants/",
    "https://www.merchantcircle.com/category/accountants",
    "https://www.superpages.com/search?search_terms=accounting&geo_location_terms=New+York%2C+NY",
    "https://www.bbb.org/search?find_text=accounting&find_loc=New+York%2C+NY",
    # Accounting-specific
    "https://www.cpadirectory.com/",
    "https://www.taxbuzz.com/find-the-best-tax-preparer/new-york/new-york",
    "https://www.accountantsworld.com/",
    "https://www.accountingweb.com/",
    "https://www.ifac.org/about-ifac/membership/members",
    "https://www.nasba.org/",
    "https://www.aicpa-cima.com/forthepublic/findacpa",
    # Trade press rankings (article-style listings)
    "https://www.accountingtoday.com/data/top-100-firms",
    "https://www.insightfulaccountant.com/",
    "https://www.cpapracticeadvisor.com/",
    # Local/regional
    "https://www.nysscpa.org/",
    "https://www.calcpa.org/",
    "https://directory.tag-online.org/",
    "https://www.thumbtack.com/k/accountants/near-me/",
    "https://www.bark.com/en/us/accounting/",
    "https://www.sortlist.com/accounting",
    "https://www.goodfirms.co/accounting",
    "https://clutch.co/accounting",
]

LINKISH = re.compile(r'href="(https?://[^"]+)"', re.I)

async def main() -> int:
    async with Fetcher(settings) as fetcher:
        async def probe(url: str) -> tuple:
            try:
                r = await fetcher.fetch(url)
            except Exception as exc:
                return (url, f"EXC {type(exc).__name__}", 0, 0, str(exc)[:60])
            host = urlparse(url).netloc.replace("www.", "")
            ext = set()
            for m in LINKISH.findall(r.html or ""):
                h = urlparse(m).netloc.replace("www.", "")
                if h and host not in h:
                    ext.add(h)
            return (url, r.status.name, r.http_status or 0, len(r.html or ""),
                    f"{len(ext)} ext hosts" if r.html else (r.error or "")[:60])

        results = await asyncio.gather(*(probe(u) for u in CANDIDATES))

    print(f"{'STATUS':<22}{'HTTP':<6}{'BYTES':>9}  {'SIGNAL':<18} URL")
    for url, status, code, size, signal in sorted(results, key=lambda r: r[1]):
        print(f"{status:<22}{code:<6}{size:>9}  {signal:<18} {url}")
    return 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
