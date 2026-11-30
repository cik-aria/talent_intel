"""
sync_deletions.py — Pull PocketBase 'deletions' tombstones into git so
build_data.py (running on Cloudflare Pages CI) can honour UI deletes.

Workflow:
  1. UI delete writes a row in PocketBase 'deletions' collection
  2. Run this script LOCALLY to fetch all tombstone slugs and update
     config/deleted_slugs.json
  3. Also deletes the matching people/<slug>.json so the file is gone
     from git too
  4. Commit + push — Cloudflare rebuilds and the directory no longer
     shows the deleted people

Usage:
    python scripts/sync_deletions.py
    python scripts/sync_deletions.py --dry-run
    python scripts/sync_deletions.py --url http://localhost:8090
"""

import argparse
import json
import os
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    print("pip install requests", file=sys.stderr)
    sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:
    pass

ROOT       = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
CONFIG     = ROOT / "config" / "deleted_slugs.json"


def auth(pb_url: str, email: str, password: str) -> str | None:
    for path in ("/api/collections/_superusers/auth-with-password",
                 "/api/admins/auth-with-password"):
        try:
            r = requests.post(f"{pb_url}{path}",
                              json={"identity": email, "password": password},
                              timeout=10)
            if r.status_code == 200:
                return r.json().get("token")
        except Exception:
            continue
    return None


def fetch_tombstoned_slugs(pb_url: str, token: str) -> set:
    slugs = set()
    page  = 1
    headers = {"Authorization": f"Bearer {token}"}
    while True:
        r = requests.get(f"{pb_url}/api/collections/deletions/records",
                         headers=headers,
                         params={"page": page, "perPage": 500, "fields": "slug"},
                         timeout=15)
        if r.status_code != 200:
            print(f"  HTTP {r.status_code} on page {page}", file=sys.stderr)
            break
        data = r.json()
        for item in data.get("items", []):
            if item.get("slug"):
                slugs.add(item["slug"])
        if page >= data.get("totalPages", 0):
            break
        page += 1
    return slugs


def load_local_slugs() -> set:
    if not CONFIG.exists():
        return set()
    try:
        d = json.loads(CONFIG.read_text(encoding="utf-8"))
        return set(d.get("slugs", []))
    except Exception:
        return set()


def write_local_slugs(slugs: set):
    payload = {
        "_comment": ("Slugs deleted via the UI (or manually). build_data.py "
                     "skips these so they don't appear on the directory page. "
                     "Sync from PB via scripts/sync_deletions.py."),
        "slugs": sorted(slugs),
    }
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                      encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.getenv("POCKETBASE_URL", "http://localhost:8090"))
    ap.add_argument("--email", default=os.getenv("PB_ADMIN_EMAIL", ""))
    ap.add_argument("--password", default=os.getenv("PB_ADMIN_PASSWORD", ""))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not args.email or not args.password:
        print("ERROR: PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD must be set", file=sys.stderr)
        return 1

    token = auth(args.url, args.email, args.password)
    if not token:
        print(f"ERROR: could not authenticate to {args.url}", file=sys.stderr)
        return 1

    pb_slugs    = fetch_tombstoned_slugs(args.url, token)
    local_slugs = load_local_slugs()
    new_slugs   = pb_slugs - local_slugs

    print(f"PB tombstones:    {len(pb_slugs)}")
    print(f"Local file:       {len(local_slugs)}")
    print(f"New to add:       {len(new_slugs)}")

    if new_slugs:
        for s in sorted(new_slugs):
            print(f"  + {s}")

    # Delete matching JSON files so they're removed from git
    file_removed = 0
    for slug in pb_slugs:
        path = PEOPLE_DIR / f"{slug}.json"
        if path.exists():
            if args.dry_run:
                print(f"  [dry] would rm {path.name}")
            else:
                path.unlink()
            file_removed += 1
    print(f"JSON files removed: {file_removed}")

    if args.dry_run:
        print("\n[dry-run] No files written.")
        return 0

    # Union: keep local entries even if not in PB (in case someone manually added)
    merged = local_slugs | pb_slugs
    write_local_slugs(merged)
    print(f"\nWrote {CONFIG} with {len(merged)} slug(s)")
    print("Now commit the changes:")
    print("  git add config/deleted_slugs.json people/")
    print("  git commit -m 'Sync deletions from PocketBase tombstones'")
    print("  git push")
    return 0


if __name__ == "__main__":
    sys.exit(main())
