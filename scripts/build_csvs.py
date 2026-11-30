"""Export PocketBase snapshots to private CSV report caches.

Use --snapshot for a verified recent snapshot; otherwise fetch live PocketBase.
Person IDs are PocketBase IDs. Role IDs identify rows within this export only.
Legacy schema validation is available through --validate-only.
"""

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
OUTPUT_DIR = ROOT / "var" / "report_cache" / "csv"
sys.path.insert(0, str(ROOT))
from talent_ingest.pocketbase import load_snapshot, refresh, people_by_id


def load_schema() -> dict:
    with open(CONFIG_DIR / "schema.json", encoding="utf-8") as f:
        return json.load(f)


def snapshot_records(snapshot, batch_filter=None):
    """Adapt database fields to the established CSV column names."""
    records = []
    for pid, person in people_by_id(snapshot).items():
        person = dict(person)
        metadata = dict(person.get("_metadata") or {})
        for key in ("batch_source", "profiled_date", "profile_model", "last_updated"):
            if key in person:
                metadata[key] = person[key]
        person["_metadata"] = metadata
        if batch_filter and metadata.get("batch_source") != batch_filter:
            continue
        person["risk_profile"] = {**(person.get("risk_profile") or {}), **{
            target: person[source] for target, source in (
                ("risk_level", "risk_level"), ("risk_notes", "risk_notes"),
                ("scanned_date", "risk_scanned_date")) if source in person}}
        records.append((Path(pid), person))
    return records


def validate_person(filepath: Path, person: dict, schema: dict, orgs: dict) -> list[str]:
    """Return list of validation error messages (empty if valid)."""
    errors = []
    name = person.get("full_name") or filepath.name

    # Required top-level fields
    required = ["full_name", "availability_signal", "data_quality"]
    for field in required:
        if field not in person or person[field] in (None, ""):
            errors.append(f"{name}: missing required field '{field}'")

    # Availability signal
    avail = person.get("availability_signal", "")
    avail_starts = [a for a in schema["vocabularies"]["availability_signals"] if avail.startswith(a)]
    if avail and not avail_starts:
        errors.append(f"{name}: availability_signal '{avail}' must start with one of: {schema['vocabularies']['availability_signals']}")

    # Data quality
    if person.get("data_quality") not in schema["vocabularies"]["data_quality"]:
        errors.append(f"{name}: data_quality must be one of {schema['vocabularies']['data_quality']}")

    # current_primary_org_id must exist in orgs registry
    org_id = person.get("current_primary_org_id")
    if org_id and org_id not in orgs["organisations"]:
        print(f"  WARN: {name}: current_primary_org_id '{org_id}' not in orgs registry", file=sys.stderr)

    # Roles validation
    roles = person.get("roles", [])
    if not roles:
        errors.append(f"{name}: must have at least one role")
    for i, role in enumerate(roles):
        role_org = role.get("org_id")
        if role_org and role_org not in orgs["organisations"]:
            print(f"  WARN: {name}: role[{i}] org_id '{role_org}' not in orgs registry (skipping)", file=sys.stderr)
        if role.get("role_category") not in schema["vocabularies"]["role_categories"]:
            errors.append(f"{name}: role[{i}] role_category '{role.get('role_category')}' not in vocabulary")

    # At least one role must be is_current=true
    if roles and not any(r.get("is_current") for r in roles):
        print(f"  WARN: {name}: no role has is_current=true (former officer?)", file=sys.stderr)

    return errors


def assign_person_ids(records: list[tuple[Path, dict]]) -> dict:
    """Keep database IDs, including distinct people with identical names."""
    return {person["id"]: person["id"] for _, person in records}


def assign_role_ids(records: list[tuple[Path, dict]], person_id_map: dict) -> list[dict]:
    """Flatten all roles. A role carrying a persistent history_id keeps it as its role ID so
    exports join back to person_history; only legacy roles without one get a sequential
    ROL00001 ID, which is an export artefact and never a stable identifier."""
    all_roles = []
    role_counter = 1

    sorted_records = sorted(records, key=lambda r: r[1].get("full_name", "").lower())
    for filepath, person in sorted_records:
        name = person.get("full_name", "")
        person_id = person_id_map[person["id"]]
        for role in person.get("roles", []):
            role_record = dict(role)
            role_record["_role_id"] = role.get("history_id") or f"ROL{role_counter:05d}"
            role_record["_person_id"] = person_id
            role_record["_person_name"] = name
            all_roles.append(role_record)
            role_counter += 1

    return all_roles


def serialize_person_row(person: dict, person_id: str, schema: dict, now_iso: str) -> dict:
    """Convert person JSON to flat CSV row matching schema persons_columns."""
    metadata = person.get("_metadata", {})
    return {
        "person_id": person_id,
        "full_name": person.get("full_name", ""),
        "name_honorifics": person.get("name_honorifics", ""),
        "preferred_name": person.get("preferred_name", ""),
        "gender": person.get("gender", ""),
        "estimated_age": person.get("estimated_age", ""),
        "nationality": person.get("nationality", ""),
        "location": person.get("location", ""),
        "current_primary_role": person.get("current_primary_role", ""),
        "current_primary_org": person.get("current_primary_org", ""),
        "current_primary_org_id": person.get("current_primary_org_id", ""),
        "career_stage": person.get("career_stage", ""),
        "years_total_experience": person.get("years_total_experience", ""),
        "years_in_current_role": person.get("years_in_current_role", ""),
        "num_employers": person.get("num_employers", ""),
        "num_current_boards": person.get("num_current_boards", ""),
        "num_past_boards": person.get("num_past_boards", ""),
        "avg_tenure_years": person.get("avg_tenure_years", ""),
        "longest_tenure_years": person.get("longest_tenure_years", ""),
        "industry_experience": person.get("industry_experience", ""),
        "career_trajectory_summary": person.get("career_trajectory_summary", ""),
        "last_job_change_year": person.get("last_job_change_year", ""),
        "education_summary": person.get("education_summary", ""),
        "key_qualifications": person.get("key_qualifications", ""),
        "core_skills": person.get("core_skills", ""),
        "languages": person.get("languages", ""),
        "notable_achievements": person.get("notable_achievements", ""),
        "public_presence_level": person.get("public_presence_level", ""),
        "media_visibility": person.get("media_visibility", ""),
        "published_works": person.get("published_works", ""),
        "availability_signal": person.get("availability_signal", ""),
        "data_quality": person.get("data_quality", ""),
        "extraction_confidence": person.get("extraction_confidence", ""),
        "source_linkedin": person.get("source_linkedin", ""),
        "source_other": person.get("source_other", ""),
        "risk_level": person.get("risk_profile", {}).get("risk_level", ""),
        "risk_notes": person.get("risk_profile", {}).get("risk_notes", ""),
        "risk_scanned_date": person.get("risk_profile", {}).get("scanned_date", ""),
        "profiled_date": metadata.get("profiled_date", ""),
        "profile_model": metadata.get("profile_model", ""),
        "last_updated": metadata.get("last_updated", ""),
    }


def serialize_role_row(role: dict, now_iso: str) -> dict:
    """Convert role dict to flat CSV row matching schema roles_columns."""
    return {
        "role_id": role["_role_id"],
        "person_id": role["_person_id"],
        "person_name": role["_person_name"],
        "org_id": role.get("org_id", ""),
        "organization": role.get("organization", ""),
        "role_title": role.get("role_title", ""),
        "role_category": role.get("role_category", ""),
        "role_subcategory": role.get("role_subcategory", ""),
        "seniority": role.get("seniority", ""),
        "year_from": role.get("year_from") if role.get("year_from") else "",
        "year_from_precision": role.get("year_from_precision", ""),
        "month_from": role.get("month_from", ""),
        "year_to": role.get("year_to") if role.get("year_to") else "",
        "year_to_precision": role.get("year_to_precision", ""),
        "is_current": "TRUE" if role.get("is_current") else "FALSE",
        "status": role.get("status", ""),
        "tenure_years": role.get("tenure_years", ""),
        "tenure_display": role.get("tenure_display", ""),
        "concurrent": "TRUE" if role.get("concurrent") else "FALSE",
        "primary_role": "TRUE" if role.get("primary_role") else "FALSE",
        "employment_type": role.get("employment_type", ""),
        "scope": role.get("scope", ""),
        "sector_transition": role.get("sector_transition", ""),
        "move_type": role.get("move_type", ""),
        "source": role.get("source", ""),
        "source_confidence": role.get("source_confidence", ""),
        "extraction_date": now_iso,
        "notes": role.get("notes", ""),
    }


def write_csv(filepath: Path, columns: list[str], rows: list[dict]) -> None:
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        for row in rows:
            full = {c: row.get(c, "") for c in columns}
            writer.writerow(full)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export CSV caches from PocketBase")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--report", type=Path,
                        help="Export from a relational-v2 report cache (build_data.py --relational) instead of a legacy snapshot")
    parser.add_argument("--batch")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.report:
        if args.snapshot or args.batch or args.validate_only:
            parser.error("--report takes no --snapshot/--batch/--validate-only; validation belongs to the relational model")
        from talent_ingest.pocketbase import load_report
        report = load_report(args.report)
        if report["_cache"].get("report_model") != "relational-v2":
            parser.error("--report requires a relational-v2 report cache; legacy caches use --snapshot")
        records = [(Path(p["_pid"]), p) for p in report["people"]]
        snapshot = None
    else:
        snapshot = load_snapshot(args.snapshot or refresh())
        records = snapshot_records(snapshot, args.batch)
    schema = load_schema()
    if args.validate_only:
        orgs = {"organisations": {r["org_id"]: r for r in snapshot["collections"]["organisations"]}}
        errors = [error for path, person in records for error in validate_person(path, person, schema, orgs)]
        for error in errors:
            print(error, file=sys.stderr)
        return 1 if errors else 0
    ids = assign_person_ids(records)
    # This timestamp describes the export, not a profile verification date.
    exported_at = datetime.now(timezone.utc).isoformat()
    persons = [serialize_person_row(p, ids[p["id"]], schema, exported_at) for _, p in records]
    roles = [serialize_role_row(r, exported_at) for r in assign_role_ids(records, ids)]
    if not args.dry_run:
        # Batch filters still produce one pair; no untrusted batch value enters a path.
        write_csv(OUTPUT_DIR / "persons.csv", schema["persons_columns"], persons)
        write_csv(OUTPUT_DIR / "roles.csv", schema["roles_columns"], roles)
    print(f"PocketBase CSV cache: {len(persons)} people, {len(roles)} roles" + (" (dry run)" if args.dry_run else f" -> {OUTPUT_DIR}"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
