"""
import_proposals_new_people.py -- convert research-engine proposal files'
`new_people` entries into people/*.json records.

Reads every output/proposals/*.json, dedups the new_people (within the batch
AND against the whole existing DB by normalized name -- two companies' ARs
can profile the same person, and the engine's own global matching can't see
across files), and writes one person file per genuinely-new name in the same
shape as import_validation.make_stub, but richer: annual reports give us
age, gender, nationality, honorifics, appointment year, qualifications, and
other listed directorships (which become concurrent board roles).

Records are written WITHOUT is_manually_edited so the normal
build_data.py -> sync_to_pb.py pass owns them afterwards.

Usage:
    python scripts/import_proposals_new_people.py            # dry run (default)
    python scripts/import_proposals_new_people.py --write    # actually write files
"""

import argparse
import csv
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine_prototype import norm_name, _global_name_index
from import_existing_batches import slugify

# NOT imported from import_validation.py -- that file has no __main__ guard
# and importing it RUNS the whole xlsx-validation flow (observed: it appended
# duplicate validation notes to 1,416 people files; reverted via git).
# These three helpers are copied verbatim from there instead.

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

ROOT          = Path(__file__).resolve().parent.parent
PEOPLE_DIR    = ROOT / "people"
PROPOSALS_DIR = ROOT / "output" / "proposals"
COMPANIES_CSV = ROOT / "config" / "companies.csv"

TODAY    = date.today()
PROFILED = f"{TODAY.isoformat()}T00:00:00+00:00"


def load_org_ids() -> dict:
    """company name (lower) -> org_id from config/companies.csv."""
    out = {}
    with open(COMPANIES_CSV, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row.get("company") and row.get("org_id"):
                out[row["company"].strip().lower()] = row["org_id"].strip()
    return out


def infer_flags(d: dict) -> dict:
    pos = (d.get("position") or "").lower()
    is_chair = "chairman" in pos and not any(
        w in pos for w in ("deputy", "vice", "past"))
    is_cs = bool(re.search(
        r"\bchief\b.*\bofficer\b|\bceo\b|\bcfo\b|\bcoo\b|chief executive"
        r"|managing director|\bpresident\b", pos))
    is_board = "director" in pos or is_chair
    is_ned = bool(d.get("is_independent")) or (
        "non-executive director" in pos and "alternate" not in pos)
    return {
        "is_chairman":    is_chair,
        "is_csuite":      is_cs,
        "is_senior_mgmt": not is_board,   # profiled in the senior-mgmt section
        "is_ne_director": is_ned,
        "is_board_member": is_board,
        "is_gov":         False,          # listed-company ARs only
    }


def year_from_date(s) -> int | None:
    m = re.search(r"(19|20)\d{2}", str(s or ""))
    return int(m.group()) if m else None


def build_person(d: dict, org_ids: dict) -> dict:
    prov    = d.get("_provenance") or {}
    company = prov.get("company") or ""
    src     = prov.get("source_url") or ""
    year    = prov.get("document_year") or ""
    flags   = infer_flags(d)
    pos     = d.get("position") or ""

    cat   = infer_role_category(pos, flags["is_chairman"], flags["is_csuite"],
                                flags["is_ne_director"], False)
    sub   = infer_role_subcategory(pos, flags["is_chairman"], flags["is_csuite"])
    senio = infer_seniority(flags["is_chairman"], flags["is_csuite"],
                            flags["is_senior_mgmt"], flags["is_ne_director"])
    yfrom = year_from_date(d.get("date_appointed"))

    roles = [{
        "org_id": org_ids.get(company.lower(), ""),
        "organization": company,
        "role_title": pos,
        "role_category": cat,
        "role_subcategory": sub,
        "seniority": senio,
        "year_from": yfrom,
        "year_from_precision": "exact" if yfrom else "unknown",
        "month_from": "",
        "year_to": None,
        "year_to_precision": "n_a",
        "is_current": True,
        "status": "active",
        "tenure_years": (TODAY.year - yfrom) if yfrom else None,
        "tenure_display": "",
        "concurrent": bool(d.get("other_listed_directorships")),
        "primary_role": True,
        "employment_type": ("non_executive" if flags["is_ne_director"]
                            else "full_time"),
        "scope": "National",
        "sector_transition": "",
        "move_type": "appointment",
        "source": src,
        "source_confidence": 0.9,   # stated in the audited annual report
        "notes": (d.get("evidence") or "")[:300],
    }]
    for other in d.get("other_listed_directorships") or []:
        roles.append({
            "org_id": org_ids.get(str(other).lower(), ""),
            "organization": str(other),
            "role_title": "Director",
            "role_category": "board",
            "role_subcategory": "ned",
            "seniority": "Board",
            "year_from": None,
            "year_from_precision": "unknown",
            "month_from": "",
            "year_to": None,
            "year_to_precision": "n_a",
            "is_current": True,
            "status": "active",
            "tenure_years": None,
            "tenure_display": "",
            "concurrent": True,
            "primary_role": False,
            "employment_type": "non_executive",
            "scope": "National",
            "sector_transition": "",
            "move_type": "",
            "source": src,
            "source_confidence": 0.85,   # named in the profile, less detail
            "notes": f"Listed in {company} AR {year} profile as other directorship",
        })

    quals = d.get("qualifications") or []
    return {
        "full_name": d["full_name"],
        "name_honorifics": d.get("honorifics") or "",
        "preferred_name": "",
        "gender": d.get("gender"),
        "estimated_age": d.get("age"),
        "nationality": d.get("nationality"),
        "location": None,
        "current_primary_role": pos,
        "current_primary_org": company,
        "current_primary_org_id": org_ids.get(company.lower(), ""),
        "career_stage": None,
        "years_total_experience": None,
        "years_in_current_role": (TODAY.year - yfrom) if yfrom else None,
        "num_employers": None,
        "num_current_boards": (1 if flags["is_board_member"] else 0)
                              + len(d.get("other_listed_directorships") or []),
        "num_past_boards": 0,
        "avg_tenure_years": None,
        "longest_tenure_years": None,
        "industry_experience": None,
        "career_trajectory_summary": None,
        "last_job_change_year": yfrom,
        "education_summary": "; ".join(quals) if quals else None,
        "key_qualifications": "; ".join(quals) if quals else None,
        "core_skills": None,
        "languages": None,
        "notable_achievements": None,
        "public_presence_level": None,
        "media_visibility": None,
        "published_works": None,
        "availability_signal": None,
        "data_quality": "medium",
        "extraction_confidence": 0.9,
        "source_linkedin": "",
        "source_other": [src] if src else [],
        **flags,
        "_metadata": {
            "batch_source":   "research_engine_ar",
            "profiled_date":  PROFILED,
            "last_updated":   PROFILED,
            "profile_model":  "claude-haiku-4-5",
            "research_notes": (f"Extracted from {company} annual report {year} "
                               f"director/senior-management profiles. "
                               f"Evidence: {(d.get('evidence') or '')[:200]}"),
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


# patronymic/connector tokens that vary freely between sources ("Hasyyati
# binti Shukri" vs "Hasyyati Shukri", "Gunavathi A/P Subramaniam" vs
# "Gunavathi Subramaniam")
_CONNECTOR_TOKENS = {"bin", "binti", "bt", "bte", "al", "ap", "a", "l", "p",
                     "s", "o", "anak", "ak"}


def name_tokens(name: str) -> frozenset:
    """Order-insensitive token set: catches Chinese vs Western name order
    ('Tham Wei Mei' == 'Wei Mei Tham' -- the DB holds Protasco's board under
    Western order while the AR prints Chinese order) and patronymic noise."""
    toks = norm_name(name).split()
    return frozenset(t for t in toks if t not in _CONNECTOR_TOKENS)


def find_existing(d: dict, gidx: dict, tset_idx: dict, org_people: dict):
    """Return (slug, how) if this extracted person already exists, else None.
    1. exact normalized-name match (global)
    2. order-insensitive token-set match (global)
    3. token SUBSET match, but only among people at the SAME company --
       'Eric Lee' vs 'Eric Lee Kok Leong' at MyEG is the same person; the
       same test across the whole DB would false-positive constantly."""
    key = norm_name(d["full_name"])
    if key in gidx:
        return gidx[key][0][0], "exact-name"
    tset = name_tokens(d["full_name"])
    if tset and tset in tset_idx:
        return tset_idx[tset][0], "token-set"
    for slug, p in org_people:
        other = name_tokens(p["full_name"])
        if tset and other and (tset < other or other < tset):
            return slug, f"subset-of '{p['full_name']}' (same org)"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true",
                    help="write people/*.json (default: dry run)")
    args = ap.parse_args()

    org_ids = load_org_ids()
    gidx = _global_name_index()
    tset_idx = {}
    for _key, matches in gidx.items():
        for slug, p in matches:
            tset_idx.setdefault(name_tokens(p["full_name"]), []).append(slug)

    from engine_prototype import _our_people_at

    seen_in_batch = {}
    new, skipped_db, skipped_dup = [], [], []
    for f in sorted(PROPOSALS_DIR.glob("*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        company = data.get("company") or ""
        org_people = [(slug, p) for _k, (slug, p) in _our_people_at(company).items()]
        for d in data.get("new_people", []):
            hit = find_existing(d, gidx, tset_idx, org_people)
            if hit:
                skipped_db.append((d["full_name"], f"{hit[0]} [{hit[1]}]"))
                continue
            tkey = name_tokens(d["full_name"])
            if tkey in seen_in_batch:
                skipped_dup.append((d["full_name"], seen_in_batch[tkey]))
                continue
            seen_in_batch[tkey] = (d.get("_provenance") or {}).get("company", "?")
            new.append(d)

    print(f"proposal files scanned: {len(list(PROPOSALS_DIR.glob('*.json')))}")
    print(f"genuinely new people : {len(new)}")
    if skipped_db:
        print(f"skipped (already in DB): {len(skipped_db)}")
        for n, slug in skipped_db:
            print(f"  - {n} (= {slug})")
    if skipped_dup:
        print(f"skipped (dup within batch): {len(skipped_dup)}")
        for n, c in skipped_dup:
            print(f"  - {n} (first seen at {c})")

    written = 0
    for d in new:
        person = build_person(d, org_ids)
        # strip leading/trailing underscores slugify leaves behind when a
        # stripped honorific was the first word ("Ts. Ir. Fong" -> "_ir_fong")
        slug = slugify(d["full_name"]).strip("_")
        path = PEOPLE_DIR / f"{slug}.json"
        if path.exists():
            print(f"  !! slug collision, skipping: {slug} ({d['full_name']})")
            continue
        company = (d.get("_provenance") or {}).get("company", "?")
        print(f"  + {slug}  [{person['current_primary_role'][:45]} @ {company[:30]}]"
              f"{'' if args.write else '  (dry run)'}")
        if args.write:
            path.write_text(json.dumps(person, indent=2, ensure_ascii=False),
                            encoding="utf-8")
            written += 1

    if args.write:
        print(f"\nwrote {written} new person files -> run build_data.py + "
              f"sync_to_pb.py to push them to PocketBase")
    else:
        print("\nDRY RUN -- re-run with --write to create the files")


if __name__ == "__main__":
    main()
