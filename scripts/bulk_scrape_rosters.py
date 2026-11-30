"""
bulk_scrape_rosters.py -- Phase 1 of a two-phase roster collection: scrape
every remaining company's likely board/management pages via Firecrawl FIRST,
purely mechanically (no LLM), before any Sonnet reasoning happens.

Why split it: api_roster_collect.py's agentic loop interleaves LLM turns
with Firecrawl calls -- each company waits on the model deciding what to
map/scrape next, one round-trip at a time. Firecrawl is the actual
bottleneck (timeouts, quota), not the model, so there's no reason the two
have to be coupled. This script does the mechanical part (map -> rank
candidate URLs -> scrape the top few) for the WHOLE batch up front, purely
network-bound, so it can run at higher fan-out without waiting on any LLM
turn. Phase 2 (a Sonnet pass reading the pre-fetched pages instead of
calling tools for them) consumes what this writes.

Company website lookup: orgs/orgs.json (keyed by ORG_ID, joined via
config/companies.csv's org_id column) -- 205/206 of the current remaining
batch have a website there; anything missing is skipped and reported.

Output per company: output/engine_cache/bulk_scrape/<slug>/
    _meta.json      -- company, org_id, website, candidate URLs tried, status
    Source content is retained under var/ingestion/blobs; _meta.json points
    to a unique var/ingestion/runs/<run_id>/manifest.json with dated page hashes.

Usage:
    python scripts/bulk_scrape_rosters.py --batch output/batch_all_remaining.txt
    python scripts/bulk_scrape_rosters.py --batch output/batch_all_remaining.txt --workers 8
"""

import argparse
import csv
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse
import os

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT     = Path(__file__).resolve().parent.parent
FC_API   = "https://api.firecrawl.dev/v2"
FC_KEY   = os.getenv("FIRECRAWL_API_KEY")
OUT_DIR  = ROOT / "output" / "engine_cache" / "bulk_scrape"
SNAPSHOT_DIR = ROOT / "var" / "ingestion"
sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import atomic_json, check_source_content, save_snapshot, utc_now

# URL-path keywords that suggest a board/management page, ranked -- lower
# index = tried first. Same spirit as fetch_photos_from_sources.py's
# PREFERRED_DOMAINS ranking, applied to path segments instead of domains.
BOARD_KEYWORDS = ["board-of-director", "board_of_director", "boardofdirector",
                  "board-of-directors", "our-board", "directors", "board"]
MGMT_KEYWORDS  = ["management-team", "leadership-team", "senior-management",
                  "executive-leadership", "management", "leadership", "who-we-are"]
GENERIC_KEYWORDS = ["about-us", "corporate-information", "corporate-governance",
                    "governance", "who-we-are"]


def slugify(n: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", n.lower()).strip("_")


# Retry transient transport and HTTP failures with bounded backoff.
# Sleeping retains a worker slot; sustained rate limits can delay the batch.
FC_TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
FC_MAX_RETRIES = 3
FC_RETRY_BACKOFF_SECONDS = 2.0


def _fc_retry_delay(attempt: int, response) -> float:
    """Honour the server's own Retry-After on a 429/503 when it gives one; otherwise back off
    exponentially with jitter, so a Firecrawl-wide rate limit doesn't send every worker thread
    back in lockstep. Never wait on a permanent failure - the caller decides that before this
    runs."""
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        try:
            if retry_after is not None:
                return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass  # non-numeric Retry-After (e.g. an HTTP-date) - fall back to backoff
    return FC_RETRY_BACKOFF_SECONDS * (2 ** attempt) + random.uniform(0, 1)


def _fc_request(path: str, body: dict, timeout: int):
    """POST to the Firecrawl API, retrying network errors and transient HTTP statuses with
    bounded exponential backoff. A non-transient HTTP error (e.g. 400/401/404) is returned
    immediately, unretried, for the caller to report - retrying a request that will never
    succeed only wastes calls and time. Raises RuntimeError only once retries on a network
    error are exhausted; a terminal HTTP response (ok or not) is always returned, never raised."""
    response = None
    for attempt in range(FC_MAX_RETRIES + 1):
        try:
            response = requests.post(f"{FC_API}/{path}", headers={"Authorization": f"Bearer {FC_KEY}"},
                                      json=body, timeout=timeout)
        except requests.RequestException as exc:
            if attempt == FC_MAX_RETRIES:
                raise RuntimeError(f"{path} request failed after {attempt + 1} attempts: "
                                    f"{type(exc).__name__}") from exc
            time.sleep(_fc_retry_delay(attempt, None))
            continue
        if response.ok or response.status_code not in FC_TRANSIENT_STATUS_CODES or attempt == FC_MAX_RETRIES:
            return response
        time.sleep(_fc_retry_delay(attempt, response))
    return response


def _fc_map(url: str, search: str = None) -> list:
    body = {"url": url, "limit": 60}
    if search:
        body["search"] = search
    r = _fc_request("map", body, timeout=90)
    if not r.ok:
        raise RuntimeError(f"map HTTP {r.status_code}")
    links = r.json().get("links", [])
    return [l["url"] if isinstance(l, dict) else l for l in links]


def _fc_scrape(url: str) -> str:
    body = {"url": url, "formats": ["markdown"], "maxAge": 0, "onlyMainContent": True}
    try:
        r = _fc_request("scrape", body, timeout=180)
    except RuntimeError as e:
        return f"ERROR: {e}"
    if not r.ok:
        return f"ERROR {r.status_code}: {r.text[:300]}"
    md = r.json().get("data", {}).get("markdown", "")
    return md if md else "ERROR: empty markdown"


def rank_candidates(urls: list) -> list:
    """Reserve discovery capacity for board and management; prefer roster indexes.

    URL ranking is a coverage heuristic, not proof of entity or section completeness.
    """
    groups = [[], [], []]
    for order, url in enumerate(dict.fromkeys(urls)):
        path = urlparse(url).path.lower()
        parts = [p for p in path.split("/") if p]
        for group, keywords in enumerate((BOARD_KEYWORDS, MGMT_KEYWORDS, GENERIC_KEYWORDS)):
            if any(keyword in path for keyword in keywords):
                # A section keyword in the final segment usually denotes an index,
                # whereas a deeper child is often a single person's biography.
                terminal = parts[-1] if parts else ""
                is_index = any(keyword in terminal for keyword in keywords)
                groups[group].append((not is_index, len(parts), order, url))
                break
    for group in groups:
        group.sort()
    selected = []
    # Interleave categories so six board biographies cannot starve management.
    while any(groups) and len(selected) < 6:
        for group in groups:
            if group and len(selected) < 6:
                selected.append(group.pop(0)[-1])
    return selected


def process_cimb(company, website, org_id):
    from talent_ingest.cimb import capture
    meta = {"company": company, "org_id": org_id, "website": website,
            "adapter": "cimb-leadership-v1", "coverage": "unverified",
            "candidates": [], "failures": []}
    pages = []
    try:
        result = capture(SNAPSHOT_DIR, company, org_id)
        pages = result["pages"]
        meta.update(raw_manifest=result["raw_manifest"], endpoint=result["endpoint"],
                    candidates=[p["url"] for p in pages])
    except Exception as exc:
        meta["failures"].append({"stage": "registered_capture", "error": str(exc)})
    manifest = save_snapshot(SNAPSHOT_DIR, company=company, org_id=org_id,
                             website=website, pages=pages, failures=meta["failures"])
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    meta.update(status=saved["status"], manifest=str(manifest), run_id=saved["run_id"], scraped=saved["pages"])
    atomic_json(OUT_DIR / slugify(company) / "_meta.json", meta)
    return meta


def parse_leadership_urls(value: str) -> list[str]:
    """PocketBase leadership fields may contain newline- or pipe-separated URLs."""
    return list(dict.fromkeys(url.strip() for url in re.split(r"[|\r\n]+", value or "") if url.strip()))


def process_one(company: str, website: str, org_id: str, leadership_url: str = "") -> dict:
    """Save every attempt separately; a successful fetch is not verified coverage."""
    if not org_id:
        raise ValueError("canonical org_id is required")
    if org_id == "ORG00417":
        return process_cimb(company, website, org_id)
    slug = slugify(company)
    meta = {"company": company, "org_id": org_id, "website": website,
            "leadership_url": leadership_url, "candidates": [], "scraped": [],
            "failures": [], "coverage": "unverified"}
    # Keep discovery until registry entries carry explicit board/management coverage.
    verified = parse_leadership_urls(leadership_url)
    try:
        urls = _fc_map(website, "board of directors management leadership")
        if not urls and not verified:
            urls = _fc_map(website)
        candidates = verified + [u for u in rank_candidates(urls) if u not in verified]
    except Exception as exc:
        meta["failures"].append({"url": website, "stage": "discover", "error": str(exc)})
        candidates = verified
    meta["candidates"] = candidates
    pages = []
    for url in candidates:
        try:
            md = _fc_scrape(url)
            if not md or md.startswith("ERROR"):
                raise ValueError(md or "empty markdown")
            check_source_content(md)
            pages.append({"url": url, "content": md, "fetched_at": utc_now()})
        except Exception as exc:
            meta["failures"].append({"url": url, "stage": "fetch", "error": str(exc)})
    if not candidates and not meta["failures"]:
        meta["failures"].append({"url": website, "stage": "discover", "error": "no candidate URLs"})
    manifest = save_snapshot(SNAPSHOT_DIR, company=company, org_id=org_id, website=website,
                             pages=pages, failures=meta["failures"])
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    meta.update(status=saved["status"], manifest=str(manifest), run_id=saved["run_id"],
                scraped=saved["pages"])
    # Latest pointer is compatibility metadata only. Historical manifests never change.
    atomic_json(OUT_DIR / slug / "_meta.json", meta)
    return meta



def scan_label(org, organisations):
    """The name a company's capture folder and source manifest are filed under.

    The short `name` is used when it identifies exactly one organisation, so existing captures
    keep their folders. Short names are not unique (six organisations were all called "Malaysia"
    and overwrote each other's output), so a shared name falls back to the full legal name, and
    if that is shared too, to the name with the org_id appended.
    """
    owners = {}
    for other in organisations:
        for value in (other.get("name"), other.get("full_name")):
            if value:
                owners.setdefault(slugify(value), set()).add(other.get("org_id"))
    oid = org.get("org_id")
    for candidate in (org.get("name"), org.get("full_name")):
        if candidate and owners.get(slugify(candidate)) == {oid}:
            return candidate
    return f"{org.get('full_name') or org.get('name') or oid} ({oid})"


def resolve_batch(organisations, entries):
    """Resolve only requested organisations; never guess between ambiguous records."""
    by_id, by_name = {}, {}
    for org in organisations:
        oid = org.get("org_id")
        if not oid:
            continue
        by_id.setdefault(oid, []).append(org)
        for name in {org.get("name"), org.get("full_name")} - {None, ""}:
            by_name.setdefault(name, set()).add(oid)
    jobs, skipped, seen = [], [], set()
    for entry in entries:
        ids = {entry} if entry in by_id else by_name.get(entry, set())
        if len(ids) > 1:
            raise ValueError(f"Ambiguous PocketBase organisation name '{entry}'; use an org_id: " + ", ".join(sorted(ids)))
        if not ids:
            skipped.append(entry)
            continue
        oid = next(iter(ids))
        if len(by_id[oid]) != 1:
            raise ValueError(f"Duplicate PocketBase org_id '{oid}'; resolve the duplicate records before scraping")
        if oid in seen:
            continue
        seen.add(oid)
        org = by_id[oid][0]
        if not org.get("website"):
            skipped.append(entry)
            continue
        jobs.append((scan_label(org, organisations),
                     org["website"], oid, org.get("leadership_url", "")))
    return jobs, skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true", help="Resolve the batch without calling Firecrawl")
    args = ap.parse_args()

    try:
        companies = [line.strip() for line in args.batch.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        if not companies:
            raise ValueError("Batch file is empty; add one PocketBase organisation name or org_id per line")
        from talent_ingest.pocketbase import load_snapshot
        snapshot = load_snapshot(ROOT / 'var' / 'pb_cache' / 'latest.json')
        jobs, no_website = resolve_batch(snapshot['collections']['organisations'], companies)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    with_leadership_url = sum(bool(job[3]) for job in jobs)
    print(f"{len(jobs)} companies have a website, {len(no_website)} skipped (not found or no website in PocketBase), "
          f"{with_leadership_url} have a leadership_url")
    if no_website:
        print("  skipped: " + ", ".join(no_website))
    if args.workers < 1:
        print("ERROR: --workers must be at least 1", file=sys.stderr)
        return 1
    if args.dry_run:
        for company, website, oid, _ in jobs:
            print(f"  {oid}: {company} ({website})")
        return 0 if not no_website else 2
    if not FC_KEY:
        print("ERROR: FIRECRAWL_API_KEY not set in .env", file=sys.stderr)
        return 1
    print(f"\nScraping with {args.workers} workers...\n")

    ok = no_candidates = no_scrapes = errors = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process_one, c, w, oid, lead_url): c for c, w, oid, lead_url in jobs}
        for i, fut in enumerate(as_completed(futures), 1):
            c = futures[fut]
            try:
                meta = fut.result()
            except Exception as e:
                print(f"  [{i}/{len(jobs)}] {c}: !! ERROR {e}")
                errors += 1
                continue
            n = len(meta["scraped"])
            if meta["status"] == "fetched":
                ok += 1
                tag = "FETCHED"
            elif meta["candidates"]:
                no_scrapes += 1
                tag = meta["status"].upper()
            else:
                no_candidates += 1
                tag = "NO-CANDIDATES"
            print(f"  [{i}/{len(jobs)}] {tag:14} {c}  ({n} pages)")

    print(f"\nDONE. {ok} ok, {no_scrapes} found candidates but couldn't scrape, "
          f"{no_candidates} no candidates found, {len(no_website)} skipped (no website).")
    print(f"Output: {OUT_DIR}")
    return 0 if ok == len(jobs) and not no_website and not errors else 2


if __name__ == "__main__":
    sys.exit(main())
