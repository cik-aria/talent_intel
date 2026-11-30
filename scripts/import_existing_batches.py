"""
import_existing_batches.py — Migrate your existing AKPK/BNM/Bursa CSV batches
into per-person JSON files.

Run this ONCE to populate people/ from your existing CSVs. After this, the
JSON files become the source of truth and CSVs are derived.

Usage:
    python import_existing_batches.py /path/to/existing_csvs/

The script expects to find these files in the directory you pass:
    akpk_persons.csv, akpk_roles.csv
    akpk_batch2_persons.csv, akpk_batch2_roles.csv
    bnm_persons.csv, bnm_roles.csv
    bursa_persons.csv, bursa_roles.csv

(Skip any missing — the script processes whatever pairs it finds.)

Dedupe rule: when a person appears in multiple batches (e.g. Norhana Endut in
both AKPK B1 and BNM), the LATER batch wins for top-level fields, but ALL roles
from all batches are kept in the consolidated JSON.
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"


def slugify(name: str) -> str:
    honorifics = ["Tan Sri", "Tun", "Datuk Seri", "Dato' Seri", "Dato'", "Dato",
                  "Datuk", "Datin", "YM Raja", "Raja Datin Paduka", "Encik", "Puan",
                  "Mr", "Mrs", "Ms", "Madam", "Dr", "Professor", "YBhg.", "TS.", "Mohd"]
    cleaned = name
    for h in honorifics:
        cleaned = re.sub(rf"\b{re.escape(h)}\b\.?", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    cleaned = re.sub(r"[^\w\s]", "", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned.lower()


def parse_int(val: str) -> int | str:
    if val == "" or val is None:
        return ""
    try:
        return int(val)
    except (ValueError, TypeError):
        return val


def parse_float(val: str) -> float | str:
    if val == "" or val is None:
        return ""
    try:
        return float(val)
    except (ValueError, TypeError):
        return val


def parse_bool(val: str) -> bool:
    return str(val).strip().upper() == "TRUE"


def csv_to_persons_dict(persons_csv_path: Path, batch_source: str) -> dict[str, dict]:
    """Load persons CSV, return dict keyed by full_name."""
    out = {}
    with open(persons_csv_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = row["full_name"]
            person = {
                "full_name": name,
                "name_honorifics": row.get("name_honorifics", ""),
                "preferred_name": row.get("preferred_name", ""),
                "gender": row.get("gender", ""),
                "estimated_age": parse_int(row.get("estimated_age", "")),
                "nationality": row.get("nationality", ""),
                "location": row.get("location", ""),
                "current_primary_role": row.get("current_primary_role", ""),
                "current_primary_org": row.get("current_primary_org", ""),
                "current_primary_org_id": row.get("current_primary_org_id", ""),
                "career_stage": row.get("career_stage", ""),
                "years_total_experience": parse_int(row.get("years_total_experience", "")),
                "years_in_current_role": parse_int(row.get("years_in_current_role", "")),
                "num_employers": parse_int(row.get("num_employers", "")),
                "num_current_boards": parse_int(row.get("num_current_boards", "")),
                "num_past_boards": parse_int(row.get("num_past_boards", "")),
                "avg_tenure_years": parse_int(row.get("avg_tenure_years", "")),
                "longest_tenure_years": parse_int(row.get("longest_tenure_years", "")),
                "industry_experience": row.get("industry_experience", ""),
                "sector_diversity_score": parse_int(row.get("sector_diversity_score", "")),
                "career_trajectory_summary": row.get("career_trajectory_summary", ""),
                "last_job_change_year": parse_int(row.get("last_job_change_year", "")),
                "hay_family": row.get("hay_family", ""),
                "hay_level": row.get("hay_level", ""),
                "hay_reasoning": row.get("hay_reasoning", ""),
                "hay_confidence": parse_float(row.get("hay_confidence", "")),
                "education_summary": row.get("education_summary", ""),
                "key_qualifications": row.get("key_qualifications", ""),
                "core_skills": row.get("core_skills", ""),
                "languages": row.get("languages", ""),
                "notable_achievements": row.get("notable_achievements", ""),
                "public_presence_level": row.get("public_presence_level", ""),
                "media_visibility": row.get("media_visibility", ""),
                "published_works": row.get("published_works", ""),
                "flags": row.get("flags", ""),
                "availability_signal": row.get("availability_signal", ""),
                "data_quality": row.get("data_quality", ""),
                "extraction_confidence": parse_float(row.get("extraction_confidence", "")),
                "source_linkedin": row.get("source_linkedin", ""),
                "source_other": row.get("source_other", ""),
                "full_profile_narrative": row.get("full_profile_narrative", ""),
                "_metadata": {
                    "batch_source": batch_source,
                    "profiled_date": row.get("profiled_date", ""),
                    "last_updated": row.get("last_updated", ""),
                    "profile_model": row.get("profile_model", ""),
                    "research_notes": "",
                },
                "roles": [],
            }
            out[name] = person
    return out


def csv_to_roles(roles_csv_path: Path) -> list[dict]:
    """Load roles CSV, return list of role dicts keyed by person_name."""
    out = []
    with open(roles_csv_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            role = {
                "_person_name_for_join": row.get("person_name", ""),
                "org_id": row.get("org_id", ""),
                "organization": row.get("organization", ""),
                "role_title": row.get("role_title", ""),
                "role_category": row.get("role_category", ""),
                "role_subcategory": row.get("role_subcategory", ""),
                "seniority": row.get("seniority", ""),
                "year_from": parse_int(row.get("year_from", "")),
                "year_from_precision": row.get("year_from_precision", ""),
                "month_from": row.get("month_from", ""),
                "year_to": parse_int(row.get("year_to", "")),
                "year_to_precision": row.get("year_to_precision", ""),
                "is_current": parse_bool(row.get("is_current", "")),
                "status": row.get("status", ""),
                "tenure_years": parse_int(row.get("tenure_years", "")),
                "tenure_display": row.get("tenure_display", ""),
                "concurrent": parse_bool(row.get("concurrent", "")),
                "primary_role": parse_bool(row.get("primary_role", "")),
                "employment_type": row.get("employment_type", ""),
                "scope": row.get("scope", ""),
                "sector_transition": row.get("sector_transition", ""),
                "move_type": row.get("move_type", ""),
                "source": row.get("source", ""),
                "source_confidence": parse_float(row.get("source_confidence", "")),
                "notes": row.get("notes", ""),
            }
            out.append(role)
    return out


def merge_roles_into_people(people: dict[str, dict], roles: list[dict]) -> None:
    """Attach roles to their person by name match."""
    for role in roles:
        name = role.pop("_person_name_for_join", "")
        if name in people:
            people[name].setdefault("roles", []).append(role)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source_dir", help="Directory containing existing batch CSV files")
    args = parser.parse_args()

    src = Path(args.source_dir)
    if not src.is_dir():
        print(f"ERROR: not a directory: {src}", file=sys.stderr)
        return 1

    PEOPLE_DIR.mkdir(parents=True, exist_ok=True)

    # Define the batches in import order — earlier batches get overwritten by later ones for top-level fields
    batches = [
        ("akpk", "akpk_persons.csv", "akpk_roles.csv"),
        ("akpk_b2", "akpk_batch2_persons.csv", "akpk_batch2_roles.csv"),
        ("bnm", "bnm_persons.csv", "bnm_roles.csv"),
        ("bursa", "bursa_persons.csv", "bursa_roles.csv"),
    ]

    consolidated: dict[str, dict] = {}

    for batch_name, persons_file, roles_file in batches:
        ppath = src / persons_file
        rpath = src / roles_file
        if not ppath.exists() or not rpath.exists():
            print(f"  Skipping {batch_name}: file(s) missing")
            continue

        print(f"  Importing {batch_name}: {ppath.name} + {rpath.name}")
        batch_people = csv_to_persons_dict(ppath, batch_name)
        batch_roles = csv_to_roles(rpath)
        merge_roles_into_people(batch_people, batch_roles)

        # Merge into consolidated; later batches WIN for top-level (most current data),
        # but all roles get carried forward.
        for name, person in batch_people.items():
            if name in consolidated:
                # Merge: keep all roles, take newer batch's top-level fields if they look more recent
                existing_roles = consolidated[name].get("roles", [])
                new_roles = person.get("roles", [])

                # Dedupe roles by (org_id, role_title, year_from)
                seen = set()
                merged_roles = []
                for r in existing_roles + new_roles:
                    key = (r.get("org_id"), r.get("role_title"), r.get("year_from"))
                    if key not in seen:
                        seen.add(key)
                        merged_roles.append(r)

                # Take top-level from later batch (they're processed in order)
                consolidated[name] = person
                consolidated[name]["roles"] = merged_roles
                consolidated[name]["_metadata"]["research_notes"] = (
                    f"Merged from multiple batches: {consolidated[name]['_metadata'].get('research_notes', '')} + {batch_name}"
                )
            else:
                consolidated[name] = person

    # Write per-person JSON
    written = 0
    for name, person in consolidated.items():
        slug = slugify(name)
        outpath = PEOPLE_DIR / f"{slug}.json"
        with open(outpath, "w", encoding="utf-8") as f:
            json.dump(person, f, indent=2, ensure_ascii=False)
        written += 1
        print(f"  ✓ {outpath.name}")

    print(f"\n=== Imported {written} unique person(s) into {PEOPLE_DIR} ===")
    print(f"Run `python scripts/build_csvs.py` to regenerate CSVs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
