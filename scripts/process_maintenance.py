"""
process_maintenance.py — Execute queued maintenance jobs from the edit UI.

The edit page's Maintenance section writes requests to PocketBase's
'maintenance_queue' collection. This script (run on the server) pulls
pending rows and executes them:

  rescan_photo    → clear photo_url, re-fetch via fetch_photos_from_sources
  rescan_profile  → re-run Phase 3 (deep profile) for that person
  merge           → append (keep=target_slug, drop=slug) to duplicates.csv

After processing, marks each row status=done (or error) and prints a summary.

Usage (on VPS, with venv active):
    python scripts/process_maintenance.py
    python scripts/process_maintenance.py --dry-run
    python scripts/process_maintenance.py --provider searxng   # cheap rescans

Then rebuild + push:
    python scripts/build_relationships.py
    python build_data.py
    python scripts/push_to_pocketbase.py
"""

import argparse
import csv
import json
import os
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    print("pip install requests", file=sys.stderr); sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:
    pass

ROOT       = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
DUP_CSV    = ROOT / "config" / "duplicates.csv"
PB_URL     = os.getenv("POCKETBASE_URL", "http://localhost:8090").rstrip("/")

sys.path.insert(0, str(Path(__file__).parent))


def auth() -> str | None:
    email = os.getenv("PB_ADMIN_EMAIL", "")
    pwd   = os.getenv("PB_ADMIN_PASSWORD", "")
    for path in ("/api/collections/_superusers/auth-with-password",
                 "/api/admins/auth-with-password"):
        try:
            r = requests.post(f"{PB_URL}{path}",
                              json={"identity": email, "password": pwd}, timeout=10)
            if r.status_code == 200:
                return r.json().get("token")
        except Exception:
            continue
    return None


def fetch_pending(token: str) -> list:
    r = requests.get(f"{PB_URL}/api/collections/maintenance_queue/records",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"filter": 'status="pending"', "perPage": 200},
                     timeout=15)
    if r.status_code != 200:
        return []
    return r.json().get("items", [])


def mark(token: str, rec_id: str, status: str, result: str = ""):
    requests.patch(f"{PB_URL}/api/collections/maintenance_queue/records/{rec_id}",
                   headers={"Authorization": f"Bearer {token}"},
                   json={"status": status, "result": result[:500]}, timeout=10)


def do_rescan_photo(slug: str, provider: str) -> str:
    fpath = PEOPLE_DIR / f"{slug}.json"
    if not fpath.exists():
        return "profile JSON not found"
    d = json.loads(fpath.read_text(encoding="utf-8"))
    # Clear existing photo fields
    for k in ("photo_url", "photo_source", "photo_confidence",
              "photo_context_url", "photo_extractor", "photo_qid"):
        d.pop(k, None)
    fpath.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")

    # Re-fetch via SearXNG bio-page discovery + scrape
    from lib.searxng_search import find_person_pages, is_available
    from fetch_photos_from_sources import extract_image_from_page, is_valid_url
    name = d.get("full_name", "")
    org  = d.get("current_primary_org", "")
    if not is_available():
        return "cleared photo, but SearXNG unavailable for re-fetch"
    pages = find_person_pages(name, org, max_results=5)
    for page in pages:
        url = page.get("url", "")
        if not is_valid_url(url):
            continue
        try:
            res = extract_image_from_page(url, name_hint=name)
        except Exception:
            res = None
        if res:
            d["photo_url"]         = res["image_url"]
            d["photo_source"]      = "searxng_scrape"
            d["photo_confidence"]  = 0.75
            d["photo_context_url"] = res["page_url"]
            fpath.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
            return f"new photo from {res['page_url'][:50]}"
    return "cleared photo, no new one found"


def do_rescan_profile(slug: str, provider: str) -> str:
    fpath = PEOPLE_DIR / f"{slug}.json"
    if not fpath.exists():
        return "profile JSON not found"
    d = json.loads(fpath.read_text(encoding="utf-8"))
    from research_company import phase3_profile_person
    stub = {
        "full_name":      d.get("full_name", ""),
        "name_honorifics": d.get("name_honorifics", ""),
        "role_title":     d.get("current_primary_role", ""),
    }
    org    = d.get("current_primary_org", "")
    org_id = d.get("current_primary_org_id", "")
    batch  = d.get("_metadata", {}).get("batch_source", "manual")
    model  = "gemini-2.0-flash"
    result = phase3_profile_person(stub, org, org_id, batch, provider, model)
    if not result:
        return "rescan returned no data"
    # Preserve photo fields from the old profile
    for k in ("photo_url", "photo_source", "photo_confidence", "photo_context_url"):
        if d.get(k) and not result.get(k):
            result[k] = d[k]
    fpath.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return f"rescanned ({len(result.get('roles', []))} roles)"


def do_merge(drop_slug: str, keep_slug: str) -> str:
    if not (PEOPLE_DIR / f"{keep_slug}.json").exists():
        return f"target {keep_slug} not found"
    # Append to duplicates.csv
    drop_name = keep_name = ""
    for s, var in [(drop_slug, "drop"), (keep_slug, "keep")]:
        fp = PEOPLE_DIR / f"{s}.json"
        if fp.exists():
            nm = json.loads(fp.read_text(encoding="utf-8")).get("full_name", "")
            if var == "drop": drop_name = nm
            else: keep_name = nm
    is_new = not DUP_CSV.exists()
    with open(DUP_CSV, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["keep_slug","drop_slug","keep_name","drop_name","reason"])
        if is_new:
            w.writeheader()
        w.writerow({"keep_slug": keep_slug, "drop_slug": drop_slug,
                    "keep_name": keep_name, "drop_name": drop_name,
                    "reason": "merge requested via edit UI"})
    return f"queued merge into {keep_slug} (duplicates.csv) — rebuild to apply"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--provider", default="searxng",
                    choices=["searxng", "gemini", "perplexity", "anthropic", "deepseek"])
    args = ap.parse_args()

    token = auth()
    if not token:
        print("ERROR: could not authenticate to PocketBase", file=sys.stderr)
        return 1

    pending = fetch_pending(token)
    if not pending:
        print("No pending maintenance jobs.")
        return 0

    print(f"Processing {len(pending)} pending job(s)...\n")
    done = errs = 0
    for job in pending:
        action = job.get("action", "")
        slug   = job.get("slug", "")
        target = job.get("target_slug", "")
        print(f"  [{action}] {slug}" + (f" -> {target}" if target else ""))

        if args.dry_run:
            print("     (dry-run, skipped)")
            continue

        try:
            if action == "rescan_photo":
                result = do_rescan_photo(slug, args.provider)
            elif action == "rescan_profile":
                result = do_rescan_profile(slug, args.provider)
            elif action == "merge":
                result = do_merge(slug, target)
            else:
                result = f"unknown action: {action}"
            mark(token, job["id"], "done", result)
            print(f"     -> {result}")
            done += 1
        except Exception as e:
            mark(token, job["id"], "error", str(e))
            print(f"     ERROR: {e}")
            errs += 1

    print(f"\nDone: {done} processed, {errs} errors")
    if done and not args.dry_run:
        print("\nNow rebuild + push:")
        print("  python scripts/build_relationships.py")
        print("  python build_data.py")
        print("  python scripts/sync_to_pb.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
