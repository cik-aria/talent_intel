"""
backfill_leadership_urls.py -- populate orgs.json's leadership_url field
for every company we've already successfully collected a roster for this
session, using the URL that actually worked (not a guess).

Two source pools:
  1. output/engine_cache/bulk_scrape/<slug>/_meta.json's "scraped" list
     (Phase 1) -- ONLY trusted if the matching Phase 2 result
     (api_roster_phase2/<slug>.json) confirms company_status="ok".
     Phase 1 alone proves nothing: it "succeeds" whenever firecrawl_map+
     scrape returns *some* content, even for a non-existent company.
     Confirmed live: Vertiq Capital Sdn Bhd's own registered website
     (vertiq-capital.com, itself wrong) resolved to an unrelated
     European hospitality firm's site, and Phase 1 happily scraped 3
     pages from it and reported status="ok" -- only Phase 2 (Sonnet)
     caught that "Vertiq Capital Sdn Bhd" isn't a real Malaysian entity.
  2. output/engine_cache/api_roster/<slug>.json's "sources" list
     (original single-phase api_roster_collect.py pipeline) -- already
     self-validated (company_status="ok" required).

Every candidate URL, from either pool, must ALSO pass:
  - same registrable domain as the org's own "website" field (catches
    the Vertiq class of bug even without the Phase 2 cross-check, and
    rules out third-party news/aggregator hits like businesstoday.com.my
    or simplywall.st that showed up in an early unfiltered dry-run)
  - not a PDF and not a charter/policy/terms-of-reference document
    (Board Charter, Fit & Proper Policy, ToR PDFs kept getting ranked
    above real roster pages purely because "board"/"directors" appears
    in the filename)

A company with no URL passing all of this is left alone rather than
guessing.

Writes to orgs/orgs.json AND pushes each change directly to the
PocketBase organisations collection (same upsert pattern as
setup_orgs_collection.py) so both stay in sync in one pass.

Usage:
    python scripts/backfill_leadership_urls.py
    python scripts/backfill_leadership_urls.py --dry-run
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT   = Path(__file__).resolve().parent.parent
PB_URL = os.getenv("POCKETBASE_URL", "").rstrip("/")

BOARD_KEYWORDS = ["board-of-director", "board_of_director", "boardofdirector",
                  "board-of-directors", "our-board", "directors", "board"]
MGMT_KEYWORDS  = ["management-team", "leadership-team", "senior-management",
                  "executive-leadership", "management", "leadership"]
# Governance DOCUMENT types, not roster listings -- these keep outranking
# real roster pages purely because "board"/"directors"/"management"/
# "leadership" appears in the URL for an unrelated reason: a news/press
# article about a single appointment, a CSR/award/training announcement
# that happens to use the word "leadership", "waste management" or a
# "management system" in a completely different sense, a self-service
# customer portal, or a subsidiary/venue's own sub-page rather than the
# parent company's actual board.
NOT_A_ROSTER = ["charter", "policy", "fit-and-proper", "fit-proper",
                "terms-of-reference", "-tor-", "_tor_",
                "news", "press-release", "media-release", "media-info",
                "csr", "award", "pledge", "programme", "certification",
                "onboarding", "dashboard", "selfcare", "waste-management",
                "management-system", "venues/"]


def slugify(n: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", n.lower()).strip("_")


def registrable_domain(url: str) -> str:
    """Best-effort eTLD+1-ish extraction -- good enough to compare two URLs
    are on 'the same site', not a strict public-suffix-list implementation."""
    host = urlparse(url).netloc.lower().split(":")[0]
    parts = host.split(".")
    return ".".join(parts[-3:]) if len(parts) >= 3 and parts[-2] in ("com", "co", "gov", "org", "net") else ".".join(parts[-2:])


def best_url(urls: list, website: str) -> str | None:
    site_domain = registrable_domain(website) if website else None

    def is_roster_candidate(u):
        path = urlparse(u).path.lower()
        if path.endswith(".pdf"):
            return False
        if any(bad in path for bad in NOT_A_ROSTER):
            return False
        if site_domain and registrable_domain(u) != site_domain:
            return False
        return True

    def score(u):
        path = urlparse(u).path.lower()
        for i, kw in enumerate(BOARD_KEYWORDS):
            if kw in path:
                return (0, i)
        for i, kw in enumerate(MGMT_KEYWORDS):
            if kw in path:
                return (1, i)
        return (9, 0)

    candidates = [u for u in urls if is_roster_candidate(u)]
    ranked = sorted(candidates, key=score)
    return ranked[0] if ranked and score(ranked[0])[0] < 9 else None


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
        return f"not found in PB"
    rec_id = items[0]["id"]
    r2 = requests.patch(f"{PB_URL}/api/collections/organisations/records/{rec_id}",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"leadership_url": leadership_url}, timeout=15)
    return "ok" if r2.status_code == 200 else f"ERROR {r2.status_code}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    orgs_path = ROOT / "orgs" / "orgs.json"
    orgs_doc = json.loads(orgs_path.read_text(encoding="utf-8"))
    orgs = orgs_doc["organisations"]

    name_to_orgid = {}
    for r in csv.DictReader(open(ROOT / "config" / "companies.csv", encoding="utf-8")):
        name_to_orgid[r.get("company") or r.get("name")] = r.get("org_id")

    found = {}  # org_id -> (company, url)

    # Pool 1: bulk_scrape Phase 1, but ONLY when Phase 2 confirmed the
    # resulting roster was accepted (company_status="ok") -- Phase 1 alone
    # proves nothing about whether the scraped content was even about the
    # right company, let alone the right page.
    phase2_dir = ROOT / "output" / "engine_cache" / "api_roster_phase2"
    phase2_ok_slugs = set()
    if phase2_dir.exists():
        for f in phase2_dir.glob("*.json"):
            if f.stem.endswith("_spec"):
                continue
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if d.get("company_status") == "ok" and d.get("roster"):
                phase2_ok_slugs.add(f.stem)

    bulk_dir = ROOT / "output" / "engine_cache" / "bulk_scrape"
    if bulk_dir.exists():
        for company_dir in bulk_dir.iterdir():
            if company_dir.name not in phase2_ok_slugs:
                continue
            meta_path = company_dir / "_meta.json"
            if not meta_path.exists():
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            urls = [s["url"] for s in meta.get("scraped", [])]
            if not urls:
                continue
            company = meta.get("company", "")
            oid = meta.get("org_id") or name_to_orgid.get(company)
            if not oid:
                continue
            url = best_url(urls, meta.get("website", ""))
            if url:
                found[oid] = (company, url)

    # Pool 2: original single-phase api_roster_collect.py results
    single_dir = ROOT / "output" / "engine_cache" / "api_roster"
    if single_dir.exists():
        for f in single_dir.glob("*.json"):
            if f.stem.endswith("_spec"):
                continue
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if d.get("company_status") != "ok" or not d.get("roster"):
                continue
            urls = d.get("sources", [])
            if not urls:
                continue
            # company name isn't stored in this file -- match via companies.csv against the slug
            company = None
            for name, oid in name_to_orgid.items():
                if slugify(name) == f.stem:
                    company = name
                    oid_match = oid
                    break
            if not company:
                continue
            if oid_match in found:
                continue  # pool 1 already has a better-verified hit
            website = orgs.get(oid_match, {}).get("website", "")
            url = best_url(urls, website)
            if url:
                found[oid_match] = (company, url)

    # Backfill means filling gaps, not second-guessing an already-set,
    # presumably human-verified value (e.g. CIMB, set manually earlier).
    already_set = {oid for oid in found if orgs.get(oid, {}).get("leadership_url")}
    for oid in already_set:
        del found[oid]

    print(f"Found leadership URLs for {len(found)} organisations "
          f"({len(already_set)} already had one, left untouched).\n")

    if args.dry_run:
        for oid, (company, url) in sorted(found.items(), key=lambda kv: kv[1][0]):
            print(f"  [NEW] {company}: {url}")
        return 0

    token = admin_auth()
    updated_local = pb_ok = pb_err = 0
    for oid, (company, url) in found.items():
        if oid not in orgs:
            continue
        if orgs[oid].get("leadership_url") == url:
            continue
        orgs[oid]["leadership_url"] = url
        updated_local += 1
        result = push_to_pb(token, oid, url)
        if result == "ok":
            pb_ok += 1
        else:
            pb_err += 1
            print(f"  {company} ({oid}): PB push failed -- {result}")

    orgs_path.write_text(json.dumps(orgs_doc, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDone -- {updated_local} orgs.json entries updated, {pb_ok} pushed to PocketBase, {pb_err} PB errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
