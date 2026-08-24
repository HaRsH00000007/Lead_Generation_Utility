from __future__ import annotations
import asyncio, re, sys, collections
from urllib.parse import urljoin, urlparse
from app.config import settings
from app.scraper.fetcher import Fetcher

HREF = re.compile(r'href="([^"]+)"', re.I)

async def main(urls):
    async with Fetcher(settings) as f:
        for url in urls:
            r = await f.fetch(url)
            print("=" * 90)
            print(url, "->", r.status.name, r.http_status, len(r.html or ""))
            if not r.html:
                continue
            links = [urljoin(r.final_url, h) for h in HREF.findall(r.html)]
            pats = collections.Counter()
            for l in links:
                p = urlparse(l)
                path = re.sub(r"\d+", "N", p.path)
                path = "/".join(path.split("/")[:4])
                pats[f"{p.netloc}{path}"] += 1
            for pat, n in pats.most_common(22):
                print(f"  {n:>4}  {pat}")

if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
