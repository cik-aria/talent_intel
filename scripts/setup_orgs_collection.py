"""
setup_orgs_collection.py -- create an "organisations" collection in
PocketBase and import orgs/orgs.json into it, so the org registry (name,
website, sector, parent) is manageable via the PB admin UI instead of only
as a local JSON file.

Fields: org_id (unique key, e.g. "ORG00001"), name, full_name, country,
sector, parent (another org_id, plain text ref -- same pattern as
people.current_primary_org_id, not a PB relation field), website,
leadership_url (the company's specific board-of-directors/leadership
page -- pre-seeding this lets Phase 1 bulk-scrape skip guessing via
keyword-ranked firecrawl_map results, which has been wrong often enough
to matter, e.g. grabbing a Board Charter PDF instead of the actual
roster page).

Rules match the existing people/talent_proposals pattern: list/view open
to any authenticated user, create/update/delete restricted to admin.

Idempotent: re-running skips collection creation if it already exists,
and upserts each org record by org_id (update if present, create if not).

Usage:
    python scripts/setup_orgs_collection.py
"""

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

ROOT = Path(__file__).resolve().parent.parent
PB_URL = os.getenv("POCKETBASE_URL", "").rstrip("/")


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


def get_collection(token, name):
    r = requests.get(f"{PB_URL}/api/collections/{name}",
                     headers={"Authorization": f"Bearer {token}"}, timeout=15)
    return r.json() if r.status_code == 200 else None


def create_collection(token):
    def text_field(name, required=False, unique=False):
        return {"name": name, "type": "text", "required": required, "unique": unique,
                "options": {"min": None, "max": None, "pattern": ""}}

    payload = {
        "name": "organisations",
        "type": "base",
        "schema": [
            text_field("org_id", required=True, unique=True),
            text_field("name", required=True),
            text_field("full_name"),
            text_field("country"),
            text_field("sector"),
            text_field("parent"),
            text_field("website"),
            text_field("leadership_url"),
        ],
        "listRule": "@request.auth.id != \"\"",
        "viewRule": "@request.auth.id != \"\"",
        "createRule": "@request.auth.role = \"admin\"",
        "updateRule": "@request.auth.role = \"admin\"",
        "deleteRule": "@request.auth.role = \"admin\"",
    }
    r = requests.post(f"{PB_URL}/api/collections",
                      headers={"Authorization": f"Bearer {token}"}, json=payload, timeout=20)
    if r.status_code not in (200, 201):
        print(f"ERROR creating collection: {r.status_code} {r.text[:500]}", file=sys.stderr)
        sys.exit(1)
    print("Created 'organisations' collection.")
    return r.json()


def upsert_org(token, org_id, fields):
    # find existing by org_id
    r = requests.get(f"{PB_URL}/api/collections/organisations/records",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"filter": f'org_id="{org_id}"', "perPage": 1}, timeout=15)
    items = r.json().get("items", []) if r.status_code == 200 else []
    body = {"org_id": org_id, **fields}
    if items:
        rec_id = items[0]["id"]
        r = requests.patch(f"{PB_URL}/api/collections/organisations/records/{rec_id}",
                           headers={"Authorization": f"Bearer {token}"}, json=body, timeout=15)
        return "updated" if r.status_code == 200 else f"ERROR {r.status_code}"
    else:
        r = requests.post(f"{PB_URL}/api/collections/organisations/records",
                          headers={"Authorization": f"Bearer {token}"}, json=body, timeout=15)
        return "created" if r.status_code == 200 else f"ERROR {r.status_code}: {r.text[:200]}"


def main():
    if not PB_URL:
        print("ERROR: POCKETBASE_URL not set in .env", file=sys.stderr)
        return 1

    token = admin_auth()

    existing = get_collection(token, "organisations")
    if existing:
        print("'organisations' collection already exists, skipping creation.")
    else:
        create_collection(token)

    orgs = json.load(open(ROOT / "orgs" / "orgs.json", encoding="utf-8"))["organisations"]
    print(f"\nImporting {len(orgs)} organisations...")

    created = updated = errors = 0
    for i, (org_id, fields) in enumerate(orgs.items(), 1):
        result = upsert_org(token, org_id, {
            "name": fields.get("name", ""),
            "full_name": fields.get("full_name", ""),
            "country": fields.get("country", ""),
            "sector": fields.get("sector", ""),
            "parent": fields.get("parent", ""),
            "website": fields.get("website", ""),
            "leadership_url": fields.get("leadership_url", ""),
        })
        if result == "created":
            created += 1
        elif result == "updated":
            updated += 1
        else:
            errors += 1
            print(f"  {org_id}: {result}")
        if i % 100 == 0:
            print(f"  [{i}/{len(orgs)}] {created} created, {updated} updated, {errors} errors so far")

    print(f"\nDone -- {created} created, {updated} updated, {errors} errors")
    print(f"PocketBase admin: {PB_URL}/_/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
