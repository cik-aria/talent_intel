"""Deprecated report-to-canonical import. CLI intentionally disabled.
Use refresh_reports.py --publish for derived caches only.
Legacy schema/client definitions are retained for compatibility with other tools.
"""

import argparse
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT      = Path(__file__).resolve().parent.parent
DATA_JSON = ROOT / "public" / "data.json"

# PocketBase collection schema

COLLECTION_SCHEMA = {
    "name": "people",
    "type": "base",
    "schema": [
        {"name": "slug",                    "type": "text",   "required": True},
        {"name": "full_name",               "type": "text",   "required": True},
        {"name": "honorifics",              "type": "text"},
        {"name": "preferred_name",          "type": "text"},
        {"name": "gender",                  "type": "text"},
        {"name": "estimated_age",           "type": "number"},
        {"name": "nationality",             "type": "text"},
        {"name": "location",                "type": "text"},
        {"name": "current_primary_role",    "type": "text"},
        {"name": "current_primary_org",     "type": "text"},
        {"name": "current_primary_org_id",  "type": "text"},
        {"name": "career_stage",            "type": "text"},
        {"name": "years_total_experience",  "type": "number"},
        {"name": "years_in_current_role",   "type": "number"},
        {"name": "num_employers",           "type": "number"},
        {"name": "num_current_boards",      "type": "number"},
        {"name": "num_past_boards",         "type": "number"},
        {"name": "avg_tenure_years",        "type": "number"},
        {"name": "longest_tenure_years",    "type": "number"},
        {"name": "industry_experience",     "type": "json",   "options": {"maxSize": 2000000}},
        {"name": "industry_experience_raw", "type": "text"},
        {"name": "career_trajectory_summary","type": "text"},
        {"name": "education_summary",       "type": "text"},
        {"name": "key_qualifications",      "type": "text"},
        {"name": "core_skills",             "type": "json",   "options": {"maxSize": 2000000}},
        {"name": "languages",               "type": "json",   "options": {"maxSize": 2000000}},
        {"name": "notable_achievements",    "type": "text"},
        {"name": "media_visibility",        "type": "text"},
        {"name": "published_works",         "type": "text"},
        {"name": "availability_signal",     "type": "text"},
        {"name": "availability_normalized", "type": "text"},
        {"name": "extraction_confidence",   "type": "number"},
        {"name": "risk_level",              "type": "text"},
        {"name": "risk_notes",              "type": "text"},
        {"name": "risk_scanned_date",       "type": "text"},
        {"name": "suited_for",              "type": "json",   "options": {"maxSize": 2000000}},
        {"name": "is_chairman",             "type": "bool"},
        {"name": "is_csuite",               "type": "bool"},
        {"name": "is_senior_mgmt",          "type": "bool"},
        {"name": "is_ne_director",          "type": "bool"},
        {"name": "is_board_member",         "type": "bool"},
        {"name": "is_gov",                  "type": "bool"},
        {"name": "org_type",                "type": "text"},
        {"name": "org_category",            "type": "text"},
        {"name": "org_industry",            "type": "text"},
        {"name": "source_linkedin",         "type": "text"},
        {"name": "photo_url",               "type": "text"},
        {"name": "photo_source",            "type": "text"},
        {"name": "photo_confidence",        "type": "number"},
        {"name": "photo_context_url",       "type": "text"},
        {"name": "photo_qid",               "type": "text"},
        {"name": "data_quality",            "type": "text"},
        {"name": "last_job_change_year",    "type": "number"},
        {"name": "public_presence_level",   "type": "text"},
        {"name": "deceased",                "type": "bool"},
        {"name": "roles",                   "type": "json",   "options": {"maxSize": 5000000}},
        {"name": "profiled_date",           "type": "text"},
        {"name": "last_updated",            "type": "text"},
        {"name": "batch_source",            "type": "text"},
        {"name": "validated",               "type": "text"},
        {"name": "validated_date",          "type": "text"},
        # UI edits set is_manually_edited so sync won't overwrite them
        {"name": "is_manually_edited",      "type": "bool"},
        {"name": "last_manual_edit",        "type": "text"},
        {"name": "last_manual_edit_by",     "type": "text"},
    ],
}

DELETIONS_SCHEMA = {
    "name": "deletions",
    "type": "base",
    "schema": [
        {"name": "slug",         "type": "text", "required": True},
        {"name": "deleted_at",   "type": "text"},
        {"name": "deleted_by",   "type": "text"},
        {"name": "reason",       "type": "text"},
    ],
}

MAINTENANCE_QUEUE_SCHEMA = {
    "name": "maintenance_queue",
    "type": "base",
    "schema": [
        {"name": "action",       "type": "text", "required": True},
        {"name": "slug",         "type": "text", "required": True},
        {"name": "target_slug",  "type": "text"},
        {"name": "requested_by", "type": "text"},
        {"name": "requested_at", "type": "text"},
        {"name": "status",       "type": "text"},
        {"name": "result",       "type": "text"},
    ],
}

# Propose-then-confirm queue for agent (agent) edits. The agent writes a
# pending proposal here; a human approves it, and only then is it applied to
# the person's record (with is_manually_edited=true). See scripts/talent_agent.py.
TALENT_PROPOSALS_SCHEMA = {
    "name": "talent_proposals",
    "type": "base",
    "schema": [
        {"name": "slug",         "type": "text", "required": True},
        {"name": "full_name",    "type": "text"},
        {"name": "changes",      "type": "json", "options": {"maxSize": 200000}},  # {field: {old, new}}
        {"name": "reason",       "type": "text"},
        {"name": "proposed_by",  "type": "text"},   # e.g. "agent"
        {"name": "proposed_at",  "type": "text"},
        {"name": "status",       "type": "text"},   # pending | approved | rejected
        {"name": "reviewed_by",  "type": "text"},
        {"name": "reviewed_at",  "type": "text"},
        {"name": "review_note",  "type": "text"},
    ],
}

# Precomputed page blobs (graph/succession/pathways) — served from PB instead
# of as static files in the Cloudflare Pages web root.
# list/view require a logged-in user (pages read with a user token); writes are
# admin-only (sync uses the admin token, which bypasses rules).
_AUTH_RULE = "@request.auth.id != \"\""
SITE_DATASETS_SCHEMA = {
    "name": "site_datasets",
    "type": "base",
    "listRule": _AUTH_RULE,
    "viewRule": _AUTH_RULE,
    "createRule": None,
    "updateRule": None,
    "deleteRule": None,
    "schema": [
        {"name": "key",     "type": "text", "required": True},
        {"name": "payload", "type": "json", "options": {"maxSize": 30000000}},
    ],
}

# key -> source file (relative to public/) for the blobs pushed to site_datasets
SITE_DATASET_FILES = {
    "relationships_graph": "relationships_graph.json",
    "succession":          "succession.json",
    "pathways":            "pathways.json",
}

# data.json person keys -> PB record fields. 'id' becomes 'slug'.
# Everything else passes through under the same name.
PASSTHROUGH_FIELDS = [
    "full_name", "honorifics", "preferred_name", "gender", "estimated_age",
    "nationality", "location", "current_primary_role", "current_primary_org",
    "current_primary_org_id", "career_stage", "years_total_experience",
    "years_in_current_role", "num_employers", "num_current_boards",
    "num_past_boards", "avg_tenure_years", "longest_tenure_years",
    "industry_experience", "industry_experience_raw",
    "career_trajectory_summary", "education_summary", "key_qualifications",
    "core_skills", "languages", "notable_achievements", "media_visibility",
    "published_works", "availability_signal", "availability_normalized",
    "extraction_confidence", "risk_level", "risk_notes", "risk_scanned_date",
    "suited_for", "is_chairman", "is_csuite", "is_senior_mgmt",
    "is_ne_director", "is_board_member", "is_gov", "org_type", "org_category",
    "org_industry", "source_linkedin", "photo_url", "photo_source",
    "photo_confidence", "photo_context_url", "data_quality",
    "last_job_change_year", "public_presence_level", "roles",
    "profiled_date", "last_updated", "batch_source", "validated",
    "validated_date",
]


def build_record(person: dict) -> dict:
    rec = {"slug": person["id"]}
    for key in PASSTHROUGH_FIELDS:
        if key in person:
            rec[key] = person[key]
    return rec


# PocketBase API client

class PocketBaseClient:
    def __init__(self, url: str):
        self.url   = url.rstrip("/")
        self.token = None

    def auth(self, email: str, password: str, as_user: bool = False):
        """Authenticate. as_user=True logs in via the users collection
        (an app-level admin like agent@example.com — can CRUD records but NOT
        create collections/schema). Otherwise superuser."""
        endpoints = (
            [f"{self.url}/api/collections/users/auth-with-password"]
            if as_user else
            [f"{self.url}/api/collections/_superusers/auth-with-password",
             f"{self.url}/api/admins/auth-with-password"]
        )
        last = None
        for endpoint in endpoints:
            r = requests.post(endpoint, json={"identity": email, "password": password}, timeout=10)
            last = r
            if r.status_code < 400:
                self.token = r.json()["token"]
                print(f"  Authenticated as {email} ({'user' if as_user else 'superuser'})")
                return
        last.raise_for_status()

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def collection_exists(self, name: str) -> bool:
        r = requests.get(f"{self.url}/api/collections/{name}",
                         headers=self._headers(), timeout=10)
        return r.status_code == 200

    def create_collection(self, schema: dict):
        r = requests.post(f"{self.url}/api/collections",
                          headers=self._headers(), json=schema, timeout=10)
        if r.status_code not in (200, 204):
            print(f"  ERROR create collection: HTTP {r.status_code}")
            print(f"  Response: {r.text[:2000]}")
            sys.exit(1)
        print(f"  Collection '{schema['name']}' created")

    def ensure_schema(self, schema: dict):
        """PATCH in any fields missing from the live collection."""
        r = requests.get(f"{self.url}/api/collections/{schema['name']}",
                         headers=self._headers(), timeout=10)
        if r.status_code != 200:
            return []
        current = r.json()
        # PB <=0.22 keeps fields under 'schema'; v0.23+ under 'fields'
        key = "schema" if "schema" in current and isinstance(current.get("schema"), list) else "fields"
        existing_names = {f["name"] for f in current.get(key, [])}
        missing = [f for f in schema["schema"] if f["name"] not in existing_names]
        if not missing:
            return []
        new_schema = list(current.get(key, [])) + missing
        r = requests.patch(f"{self.url}/api/collections/{current['id']}",
                           headers=self._headers(),
                           json={key: new_schema}, timeout=15)
        if r.status_code not in (200, 204):
            print(f"  WARN ensure_schema: HTTP {r.status_code}  {r.text[:400]}")
            return []
        added = [f["name"] for f in missing]
        print(f"  Schema patched -- added fields: {', '.join(added)}")
        return added

    def ensure_rules(self, name: str, **rules):
        """Force the given API rules on a collection (idempotent).
        Pass e.g. listRule=..., viewRule=..., createRule=..., updateRule=...
        Rules not passed are left untouched."""
        r = requests.get(f"{self.url}/api/collections/{name}",
                         headers=self._headers(), timeout=10)
        if r.status_code != 200:
            return
        cur = r.json()
        delta = {k: v for k, v in rules.items() if cur.get(k) != v}
        if not delta:
            return
        r = requests.patch(f"{self.url}/api/collections/{cur['id']}",
                           headers=self._headers(), json=delta, timeout=15)
        if r.status_code in (200, 204):
            print(f"  Rules set on '{name}': {', '.join(delta)}")
        else:
            print(f"  WARN ensure_rules({name}): HTTP {r.status_code}  {r.text[:300]}")

    def fetch_slug_map(self, collection: str, extra_fields: str = "") -> dict:
        """Return {slug: record_id} for the whole collection in one paginated
        sweep -- avoids a find-by-slug request per record during upsert."""
        fields = "id,slug" + ("," + extra_fields if extra_fields else "")
        out  = {}
        page = 1
        while True:
            r = requests.get(f"{self.url}/api/collections/{collection}/records",
                             headers=self._headers(),
                             params={"page": page, "perPage": 500, "fields": fields},
                             timeout=20)
            if r.status_code != 200:
                break
            data = r.json()
            for item in data.get("items", []):
                if item.get("slug"):
                    out[item["slug"]] = item
            if page >= data.get("totalPages", 0):
                break
            page += 1
        return out

    def fetch_all_slugs(self, collection: str) -> set:
        return set(self.fetch_slug_map(collection).keys())

    def fetch_key_map(self, collection: str) -> dict:
        """Return {key: {id, key}} for a small keyed collection (site_datasets)."""
        out = {}
        r = requests.get(f"{self.url}/api/collections/{collection}/records",
                         headers=self._headers(),
                         params={"perPage": 200, "fields": "id,key"},
                         timeout=20)
        if r.status_code == 200:
            for item in r.json().get("items", []):
                if item.get("key"):
                    out[item["key"]] = item
        return out

    def create(self, collection: str, data: dict):
        r = requests.post(f"{self.url}/api/collections/{collection}/records",
                          headers=self._headers(), json=data, timeout=20)
        r.raise_for_status()

    def update(self, collection: str, rec_id: str, data: dict):
        r = requests.patch(f"{self.url}/api/collections/{collection}/records/{rec_id}",
                           headers=self._headers(), json=data, timeout=20)
        r.raise_for_status()

    def delete(self, collection: str, rec_id: str) -> bool:
        r = requests.delete(f"{self.url}/api/collections/{collection}/records/{rec_id}",
                            headers=self._headers(), timeout=10)
        return r.status_code in (200, 204)


def sync_site_datasets(pb: "PocketBaseClient"):
    """Upsert the precomputed page blobs into the site_datasets collection.
    Each is keyed by name; the matching public/*.json file must exist locally
    (produced by build_relationships.py / build_succession.py / build_pathways.py)."""
    existing = pb.fetch_key_map("site_datasets")
    for key, fname in SITE_DATASET_FILES.items():
        fpath = ROOT / "public" / fname
        if not fpath.exists():
            print(f"  [site_datasets] SKIP {key}: {fname} not found (run its build script)")
            continue
        try:
            payload = json.loads(fpath.read_text(encoding="utf-8"))
            record  = {"key": key, "payload": payload}
            hit = existing.get(key)
            if hit:
                pb.update("site_datasets", hit["id"], record)
                verb = "updated"
            else:
                pb.create("site_datasets", record)
                verb = "created"
            size_mb = fpath.stat().st_size / 1024 / 1024
            print(f"  [site_datasets] {verb} {key} ({size_mb:.1f} MB)")
        except Exception as e:
            print(f"  [site_datasets] ERROR {key}: {e}")


# Main

def main():
    raise SystemExit("Disabled: report caches must never be pushed into PocketBase. "
                     "Use reviewed ETL proposals for writes; run build_data.py to refresh reporting from PocketBase.")


if __name__ == "__main__":
    main()
