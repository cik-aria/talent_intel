"""
import_validation.py
Apply edits from a filled-in validation_export.xlsx back to people JSON files.
Creates stub JSON files for rows tagged STATUS_FLAG = 'NEW (researched)'.

Usage:
    python scripts/import_validation.py
    python scripts/import_validation.py path/to/validation_export.xlsx

After running, rebuild:
    python build_data.py
"""

import json
import re
import sys
from datetime import date
from pathlib import Path

from openpyxl import load_workbook

ROOT       = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
TODAY      = date.today().isoformat()
PROFILED   = f"{TODAY}T00:00:00+00:00"

xlsx_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "output" / "validation_export.xlsx"
if not xlsx_path.exists():
    print("File not found:", xlsx_path)
    sys.exit(1)

print("Loading", str(xlsx_path))
wb = load_workbook(xlsx_path, data_only=True)
ws = wb["Validation"]


# Manually-edited records in PocketBase
# Records with is_manually_edited=true are the authoritative version in PB:
# sync_to_pb.py will NOT overwrite them, so an Excel fix to one of these
# people would silently never reach the site. Fetch the flagged slugs so we
# can warn about the conflict.
def fetch_manually_edited_slugs() -> set:
    import os
    import requests
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=True)
    except ImportError:
        pass
    url   = os.getenv("POCKETBASE_URL", "https://pb.example.com").rstrip("/")
    email = os.getenv("PB_ADMIN_EMAIL", "")
    pw    = os.getenv("PB_ADMIN_PASSWORD", "")
    if not email or not pw:
        return set()
    try:
        token = None
        for ep in (f"{url}/api/collections/_superusers/auth-with-password",
                   f"{url}/api/admins/auth-with-password"):
            r = requests.post(ep, json={"identity": email, "password": pw}, timeout=10)
            if r.status_code < 400:
                token = r.json()["token"]
                break
        if not token:
            return set()
        slugs, page = set(), 1
        while True:
            r = requests.get(f"{url}/api/collections/people/records",
                             headers={"Authorization": f"Bearer {token}"},
                             params={"page": page, "perPage": 500,
                                     "filter": "is_manually_edited=true",
                                     "fields": "slug"},
                             timeout=15)
            if r.status_code != 200:
                break
            data = r.json()
            slugs.update(i["slug"] for i in data.get("items", []) if i.get("slug"))
            if page >= data.get("totalPages", 0):
                break
            page += 1
        return slugs
    except Exception as e:
        print(f"  WARN: could not check PB for manually-edited records ({e}) -- "
              f"conflict warnings disabled this run")
        return set()


manual_slugs = fetch_manually_edited_slugs()
if manual_slugs:
    print(f"  PB reports {len(manual_slugs)} manually-edited record(s) -- "
          f"will warn if the xlsx changes any of them")

headers = [cell.value for cell in ws[1]]

def col_idx(name):
    return headers.index(name) if name in headers else -1

def cell(row, name):
    i = col_idx(name)
    return row[i] if i >= 0 else None


# Column -> JSON field mapping (editable cols)
COL_MAP = {
    "full_name":           "full_name",
    "honorific":           "name_honorifics",
    "gender":              "gender",
    "estimated_age":       "estimated_age",
    "nationality":         "nationality",
    "location":            "location",
    "career_stage":        "career_stage",
    "current_primary_role":"current_primary_role",
    "current_primary_org": "current_primary_org",
    "is_chairman":         "is_chairman",
    "is_csuite":           "is_csuite",
    "is_senior_mgmt":      "is_senior_mgmt",
    "is_ne_director":      "is_ne_director",
    "is_board_member":     "is_board_member",
    "is_gov":              "is_gov",
    "num_current_boards":  "num_current_boards",
    "num_past_boards":     "num_past_boards",
    "num_employers":       "num_employers",
    "years_experience":    "years_total_experience",
    "data_quality":        "data_quality",
    "confidence":          "extraction_confidence",
    "source_linkedin":     "source_linkedin",
}

BOOL_KEYS  = {"is_chairman","is_csuite","is_senior_mgmt","is_ne_director","is_board_member","is_gov"}
INT_KEYS   = {"num_current_boards","num_past_boards","num_employers","years_total_experience","estimated_age"}
FLOAT_KEYS = {"extraction_confidence"}


def cast(json_key, raw):
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    if json_key in BOOL_KEYS:
        return s.upper() == "Y"
    if json_key in INT_KEYS:
        try:
            return int(float(s))
        except ValueError:
            return None
    if json_key in FLOAT_KEYS:
        try:
            return round(float(s), 4)
        except ValueError:
            return None
    return s


def infer_role_category(role_title, is_chairman, is_csuite, is_ne_director, is_gov):
    t = (role_title or "").lower()
    if is_gov:
        return "government"
    if is_chairman or is_ne_director:
        if "executive" not in t and "ceo" not in t and "cfo" not in t:
            return "board"
    if is_csuite:
        return "executive"
    if is_ne_director or is_chairman:
        return "board"
    return "executive"


def infer_role_subcategory(role_title, is_chairman, is_csuite):
    t = (role_title or "").lower()
    if is_chairman:
        return "chairman"
    if "ceo" in t or "chief executive" in t or "managing director" in t:
        return "ceo"
    if is_csuite:
        return "c_suite"
    if "director" in t:
        return "ned"
    return "executive_director"


def infer_seniority(is_chairman, is_csuite, is_senior_mgmt, is_ne_director):
    if is_chairman or is_csuite:
        return "Executive"
    if is_ne_director:
        return "Board"
    if is_senior_mgmt:
        return "Senior Management"
    return "Senior Management"


def extract_source_url(notes_str):
    m = re.search(r"Source:\s*(https?://[^\s;,]+)", notes_str or "")
    return m.group(1) if m else ""


def make_stub(slug, row):
    """Build a minimal people JSON for a new research-sweep person."""
    name       = str(cell(row, "full_name") or "").strip()
    role       = str(cell(row, "current_primary_role") or "").strip()
    org        = str(cell(row, "current_primary_org") or "").strip()
    notes      = str(cell(row, "NOTES") or "").strip()
    batch      = str(cell(row, "batch_source") or "research_sweep_2026").strip()
    dq         = str(cell(row, "data_quality") or "low").strip()
    conf_raw   = cell(row, "confidence")
    conf       = float(conf_raw) if conf_raw else 0.3

    is_chair   = str(cell(row, "is_chairman") or "N").upper() == "Y"
    is_cs      = str(cell(row, "is_csuite") or "N").upper() == "Y"
    is_sm      = str(cell(row, "is_senior_mgmt") or "N").upper() == "Y"
    is_ned     = str(cell(row, "is_ne_director") or "N").upper() == "Y"
    is_bm      = str(cell(row, "is_board_member") or "N").upper() == "Y"
    is_gov     = str(cell(row, "is_gov") or "N").upper() == "Y"

    n_cur  = cast("num_current_boards",  cell(row, "num_current_boards"))  or 0
    n_past = cast("num_past_boards",     cell(row, "num_past_boards"))     or 0
    n_emp  = cast("num_employers",       cell(row, "num_employers"))       or None

    cat    = infer_role_category(role, is_chair, is_cs, is_ned, is_gov)
    subcat = infer_role_subcategory(role, is_chair, is_cs)
    senio  = infer_seniority(is_chair, is_cs, is_sm, is_ned)
    src    = extract_source_url(notes)

    # Build roles list from current_roles_detail if multiple roles listed
    detail = str(cell(row, "current_roles_detail") or "").strip()
    roles  = []
    if detail:
        for part in detail.split("|"):
            part = part.strip()
            if " @ " in part:
                r_title, r_org = part.split(" @ ", 1)
                is_primary = (r_title.strip() == role and r_org.strip() == org)
                r_cat   = infer_role_category(r_title, is_chair and is_primary, is_cs and is_primary, is_ned, is_gov)
                r_sub   = infer_role_subcategory(r_title, is_chair and is_primary, is_cs and is_primary)
                r_senio = infer_seniority(is_chair and is_primary, is_cs and is_primary, is_sm, is_ned)
                roles.append({
                    "org_id": "",
                    "organization": r_org.strip(),
                    "role_title": r_title.strip(),
                    "role_category": r_cat,
                    "role_subcategory": r_sub,
                    "seniority": r_senio,
                    "year_from": None,
                    "year_from_precision": "unknown",
                    "month_from": "",
                    "year_to": None,
                    "year_to_precision": "n_a",
                    "is_current": True,
                    "status": "active",
                    "tenure_years": None,
                    "tenure_display": "",
                    "concurrent": len(detail.split("|")) > 1,
                    "primary_role": is_primary,
                    "employment_type": "full_time",
                    "scope": "National",
                    "sector_transition": "",
                    "move_type": "",
                    "source": src,
                    "source_confidence": conf,
                    "notes": "",
                })

    # Fallback: single role entry
    if not roles:
        roles = [{
            "org_id": "",
            "organization": org,
            "role_title": role,
            "role_category": cat,
            "role_subcategory": subcat,
            "seniority": senio,
            "year_from": None,
            "year_from_precision": "unknown",
            "month_from": "",
            "year_to": None,
            "year_to_precision": "n_a",
            "is_current": True,
            "status": "active",
            "tenure_years": None,
            "tenure_display": "",
            "concurrent": False,
            "primary_role": True,
            "employment_type": "full_time",
            "scope": "National",
            "sector_transition": "",
            "move_type": "",
            "source": src,
            "source_confidence": conf,
            "notes": "",
        }]

    return {
        "full_name": name,
        "name_honorifics": "",
        "preferred_name": "",
        "gender": None,
        "estimated_age": None,
        "nationality": None,
        "location": None,
        "current_primary_role": role,
        "current_primary_org": org,
        "current_primary_org_id": "",
        "career_stage": None,
        "years_total_experience": None,
        "years_in_current_role": None,
        "num_employers": n_emp,
        "num_current_boards": n_cur,
        "num_past_boards": n_past,
        "avg_tenure_years": None,
        "longest_tenure_years": None,
        "industry_experience": None,
        "career_trajectory_summary": None,
        "last_job_change_year": None,
        "education_summary": None,
        "key_qualifications": None,
        "core_skills": None,
        "languages": None,
        "notable_achievements": None,
        "public_presence_level": None,
        "media_visibility": None,
        "published_works": None,
        "availability_signal": None,
        "data_quality": dq,
        "extraction_confidence": conf,
        "source_linkedin": "",
        "source_other": [src] if src else [],
        "is_chairman":    is_chair,
        "is_csuite":      is_cs,
        "is_senior_mgmt": is_sm,
        "is_ne_director": is_ned,
        "is_board_member":is_bm,
        "is_gov":         is_gov,
        "_metadata": {
            "batch_source":     batch,
            "profiled_date":    PROFILED,
            "last_updated":     PROFILED,
            "profile_model":    "manual-review",
            "research_notes":   "Stub created from research sweep — needs full extraction.",
            "validation_note":  notes,
        },
        "roles": roles,
        "risk_profile": {
            "controversies": [],
            "legal_issues": [],
            "regulatory_actions": [],
            "reputational_flags": [],
            "risk_level": "None",
            "risk_notes": "Not scanned",
            "risk_sources": [],
            "scanned_date": None,
        },
        "photo_url": "",
        "photo_source": "",
        "photo_qid": None,
        "photo_confidence": 0,
        "photo_context_url": "",
    }


# Process rows
changed_files = []
created_files = []
skipped       = []
errors        = []
manual_conflicts = []   # xlsx changed a record that PB marks manually-edited

for row in ws.iter_rows(min_row=2, values_only=True):
    slug = cell(row, "id")
    if not slug:
        continue
    slug = str(slug).strip()

    json_file  = PEOPLE_DIR / f"{slug}.json"
    status_flag = str(cell(row, "STATUS_FLAG") or "").strip()
    is_new      = not json_file.exists()

    # -- Create stub for new research-sweep entries ---------------------------
    if is_new:
        if "NEW" in status_flag.upper():
            p = make_stub(slug, row)
            json_file.write_text(
                json.dumps(p, indent=2, ensure_ascii=False),
                encoding="utf-8"
            )
            created_files.append(slug)
            print(f"[NEW] {p['full_name']} ({slug})")
        else:
            errors.append(f"NOT FOUND: {slug}")
            skipped.append(slug)
        continue

    # -- Update existing entry ------------------------------------------------
    p     = json.loads(json_file.read_text(encoding="utf-8"))
    dirty = False
    diffs = []

    for xlsx_col, json_key in COL_MAP.items():
        if xlsx_col not in headers:
            continue
        raw     = cell(row, xlsx_col)
        new_val = cast(json_key, raw)
        if new_val is None:
            continue
        old_val = p.get(json_key)
        if new_val == old_val:
            continue
        diffs.append(f"  {json_key}: {old_val!r} -> {new_val!r}")
        p[json_key] = new_val
        dirty = True
        if xlsx_col == "current_primary_role":
            for r in p.get("roles", []):
                if r.get("is_current") and r.get("primary_role"):
                    r["role_title"] = new_val
                    break

    validated_raw = cell(row, "VALIDATED")
    if validated_raw and str(validated_raw).strip().upper() == "Y":
        meta = p.setdefault("_metadata", {})
        if meta.get("validated") != "Y":
            meta["validated"]      = "Y"
            meta["validated_date"] = TODAY
            diffs.append("  _metadata.validated = 'Y'")
            dirty = True

    notes_raw = cell(row, "NOTES")
    if notes_raw and str(notes_raw).strip():
        note_str = f"{TODAY}: {str(notes_raw).strip()}"
        meta     = p.setdefault("_metadata", {})
        existing = meta.get("validation_note", "")
        if note_str not in existing:
            meta["validation_note"] = (existing + "\n" + note_str).strip() if existing else note_str
            diffs.append("  _metadata.validation_note <- appended")
            dirty = True

    if dirty:
        json_file.write_text(
            json.dumps(p, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        changed_files.append(slug)
        print(f"[OK] {p.get('full_name', slug)} ({slug})")
        for d in diffs:
            print(d)
        if slug in manual_slugs:
            manual_conflicts.append((slug, p.get("full_name", slug)))
            print(f"  !! CONFLICT: this record is manually edited in PocketBase -- "
                  f"sync will NOT push this change (see summary)")

# Summary
print(f"\n{'-'*60}")
print(f"Created : {len(created_files)} new files")
print(f"Updated : {len(changed_files)} existing files")
print(f"Skipped : {len(skipped)}")
if errors:
    print(f"Errors  : {len(errors)}")
    for e in errors[:20]:
        print(f"  {e}")

if manual_conflicts:
    print(f"\n!! {len(manual_conflicts)} CONFLICT(S) with manually-edited PB records:")
    for slug, name in manual_conflicts:
        print(f"  - {name} ({slug})")
    print("These people were edited via the web UI (or an approved the agent proposal),")
    print("so the normal sync preserves the PB version and your Excel change will")
    print("NOT reach the site. To push these anyway, either:")
    print("  a) review + clear the is_manually_edited flag on those records, or")
    print("  b) run: python scripts/sync_to_pb.py --force-overwrite-manual")
    print("     (overwrites ALL manually-edited records, not just these)")

if created_files or changed_files:
    print(f"\nNext step -> rebuild data.json:")
    print(f"  python build_data.py")
