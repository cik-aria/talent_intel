"""Map website URLs or capture a page through the Firecrawl v2 API.

map accepts a URL and optional --search filter. scrape requests fresh content
with maxAge=0 and saves Markdown under output/engine_cache/. Run --help for
arguments. A rendered response can still contain an access block or empty page."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

API = "https://api.firecrawl.dev/v2"
KEY = os.getenv("FIRECRAWL_API_KEY")
CACHE_DIR = Path(__file__).resolve().parent.parent / "output" / "engine_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _headers():
    if not KEY:
        print("ERROR: FIRECRAWL_API_KEY not set in .env")
        sys.exit(1)
    return {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}


def cmd_map(url: str, search: str | None) -> int:
    body = {"url": url, "limit": 40}
    if search:
        body["search"] = search
    r = requests.post(f"{API}/map", headers=_headers(), json=body, timeout=90)
    if not r.ok:
        print(f"ERROR {r.status_code}: {r.text[:400]}")
        return 1
    data = r.json()
    links = data.get("links") or data.get("data", {}).get("links") or []
    for l in links:
        # v2 returns objects {url, title, description}; v1 returned bare strings
        print(l["url"] if isinstance(l, dict) else l)
    if not links:
        print(f"(no links returned) raw: {json.dumps(data)[:400]}")
    return 0


def cmd_scrape(url: str) -> int:
    body = {
        "url": url,
        "formats": ["markdown"],
        "maxAge": 0,          # force a fresh render -- roster must be current
        "onlyMainContent": True,
    }
    r = requests.post(f"{API}/scrape", headers=_headers(), json=body, timeout=180)
    if not r.ok:
        print(f"ERROR {r.status_code}: {r.text[:400]}")
        return 1
    data = r.json().get("data", {})
    md = data.get("markdown", "")
    if not md:
        print(f"ERROR: empty markdown. raw keys: {list(data.keys())}")
        return 1
    out = CACHE_DIR / f"fc_{hashlib.sha1(url.encode()).hexdigest()[:12]}.md"
    meta = data.get("metadata", {})
    header = (f"<!-- source: {url}\n     scraped_at: {meta.get('scrapedAt', '?')}"
              f"\n     title: {meta.get('title', '?')} -->\n\n")
    out.write_text(header + md, encoding="utf-8")
    print(f"saved: {out}")
    print(f"title: {meta.get('title', '?')}")
    print(f"chars: {len(md):,}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("map");    m.add_argument("url"); m.add_argument("--search", default=None)
    s = sub.add_parser("scrape"); s.add_argument("url")
    args = ap.parse_args()
    sys.exit(cmd_map(args.url, args.search) if args.cmd == "map" else cmd_scrape(args.url))


if __name__ == "__main__":
    main()
