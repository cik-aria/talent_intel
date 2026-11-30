"""
discover_leadership_urls.py -- cheap URL-discovery pass: find each
company's board-of-directors AND management/leadership page URLs (they're
often separate pages -- Khazanah, CGC) via a single firecrawl_map call per
company, no scraping, no LLM. Populates orgs.json + PocketBase's
leadership_url, same validated filter as org_registry.py (domain-match,
excludes PDFs/charter/policy/news-pattern junk).

This is a discovery step, not a collection run -- it doesn't verify page
CONTENT (no scrape), only that the URL pattern looks right and is on the
company's own domain. Cheaper than the full pipeline (map is ~1 credit
vs a scrape-heavy company potentially costing 20-35), so it fits a
constrained Firecrawl budget, but is lower-confidence than a URL logged
via org_registry.py (which only fires after an LLM confirms
company_status="ok" against real scraped content). Treat this as "best
guess, ready for a scraping pass to actually verify" rather than final.

Usage:
    python scripts/discover_leadership_urls.py
    python scripts/discover_leadership_urls.py --dry-run
    python scripts/discover_leadership_urls.py --limit 30
"""

import argparse
import csv
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

from lib.org_registry import BOARD_KEYWORDS, MGMT_KEYWORDS, NOT_A_ROSTER, registrable_domain

ROOT   = Path(__file__).resolve().parent.parent
FC_API = "https://api.firecrawl.dev/v2"
FC_KEY = os.getenv("FIRECRAWL_API_KEY")
PB_URL = os.getenv("POCKETBASE_URL", "").rstrip("/")


def _fc_map(url: str, search: str) -> list:
    body = {"url": url, "search": search, "limit": 40}
    try:
        r = requests.post(f"{FC_API}/map", headers={"Authorization": f"Bearer {FC_KEY}"}, json=body, timeout=90)
    except Exception:
        return []
    if not r.ok:
        return []
    links = r.json().get("links", [])
    return [l["url"] if isinstance(l, dict) else l for l in links]


def pick_board_and_mgmt(urls: list, website: str) -> list:
    """Return up to 2 URLs: the best board-page match and the best
    separate management-page match (only if it's a genuinely different
    page from the board one)."""
    site_domain = registrable_domain(website) if website else None

    def valid(u):
        path = urlparse(u).path.lower()
        if path.endswith(".pdf"):
            return False
        if any(bad in path for bad in NOT_A_ROSTER):
            return False
        if site_domain and registrable_domain(u) != site_domain:
            return False
        return True

    candidates = [u for u in urls if valid(u)]

    def best(keywords):
        def score(u):
            path = urlparse(u).path.lower()
            for i, kw in enumerate(keywords):
                if kw in path:
                    return i
            return None
        scored = [(score(u), u) for u in candidates if score(u) is not None]
        scored.sort(key=lambda su: su[0])
        return scored[0][1] if scored else None

    board = best(BOARD_KEYWORDS)
    mgmt = best(MGMT_KEYWORDS)
    picks = [u for u in (board, mgmt) if u]
    # dedupe while preserving order
    out = []
    for u in picks:
        if u not in out:
            out.append(u)
    return out


def admin_auth():
    email = os.getenv("PB_ADMIN_EMAIL", "")
    pwd = os.getenv("PB_ADMIN_PASSWORD", "")
    for path in ("/api/collections/_superusers/auth-with-password",
                 "/api/admins/auth-with-password"):
        r = requests.post(f"{PB_URL}{path}", json={"identity": email, "password": pwd}, timeout=15)
        if r.status_code == 200:
            return r.json()["token"]
    print("ERROR: could not authenticate to PocketBase", file=sys.stderr)
    sys.exit(1)


def push_to_pb(token, org_id, leadership_url):
    r = requests.get(f"{PB_URL}/api/collections/organisations/records",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"filter": f'org_id="{org_id}"', "perPage": 1}, timeout=15)
    items = r.json().get("items", []) if r.status_code == 200 else []
    if not items:
        return "not found in PB"
    r2 = requests.patch(f"{PB_URL}/api/collections/organisations/records/{items[0]['id']}",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"leadership_url": leadership_url}, timeout=15)
    return "ok" if r2.status_code == 200 else f"ERROR {r2.status_code}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    orgs_path = ROOT / "orgs" / "orgs.json"
    doc = json.loads(orgs_path.read_text(encoding="utf-8"))
    orgs = doc["organisations"]

    rows = [r for r in csv.DictReader(open(ROOT / "config" / "companies.csv", encoding="utf-8"))
            if not r.get("type", "").startswith("Delisted") and not r.get("type", "").startswith("Defunct")]

    targets = []
    for r in rows:
        oid = r.get("org_id")
        org = orgs.get(oid)
        if org and org.get("website") and not org.get("leadership_url"):
            targets.append((oid, r.get("company"), org["website"]))
    if args.limit:
        targets = targets[:args.limit]

    print(f"{len(targets)} companies to discover URLs for.\n")

    token = None if args.dry_run else admin_auth()
    found = no_hit = errors = 0
    for i, (oid, company, website) in enumerate(targets, 1):
        try:
            urls = _fc_map(website, "board of directors management leadership")
            picks = pick_board_and_mgmt(urls, website)
        except Exception as e:
            print(f"  [{i}/{len(targets)}] ERROR {company}: {e}")
            errors += 1
            continue

        if not picks:
            no_hit += 1
            if i % 20 == 0:
                print(f"  [{i}/{len(targets)}] ... {found} found, {no_hit} no-hit so far")
            continue

        leadership_url = "\n".join(picks)
        found += 1
        print(f"  [{i}/{len(targets)}] {company}: {leadership_url}")

        if not args.dry_run:
            orgs[oid]["leadership_url"] = leadership_url
            result = push_to_pb(token, oid, leadership_url)
            if result != "ok":
                print(f"    PB push failed: {result}")

    if not args.dry_run:
        orgs_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\nDone -- {found} found, {no_hit} no candidate found, {errors} errors "
          f"(out of {len(targets)}){' [DRY RUN, nothing written]' if args.dry_run else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
