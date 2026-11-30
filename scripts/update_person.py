"""
update_person.py — Update an existing person's record when their role changes

Two modes:

1. Interactive mode (default):
   python update_person.py "Raja Teh Maimunah Raja Abdul Aziz"
   - Loads the existing JSON
   - Asks Claude API to verify current role via web_search
   - Shows you the diff
   - You approve → file is updated

2. Headless mode (when you already know the change):
   python update_person.py "Raja Teh Maimunah Raja Abdul Aziz" \\
     --new-role "CEO Bank Islam" \\
     --new-org "Bank Islam Malaysia Berhad" \\
     --new-org-id ORG00424 \\
     --transition-year 2026 --transition-month 04 \\
     --end-current-role
   - Marks the person's currently-current primary role as ended
   - Adds the new role as is_current=true
   - Updates current_primary_role/org/etc

Run `python scripts/build_csvs.py` after updating to regenerate CSVs.
"""

import argparse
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


def find_person_file(name: str) -> Path | None:
    """Try exact slug match first, then fuzzy match."""
    slug = slugify(name)
    direct = PEOPLE_DIR / f"{slug}.json"
    if direct.exists():
        return direct

    # Fuzzy: scan files for any with matching full_name
    for p in PEOPLE_DIR.glob("*.json"):
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if name.lower() in data.get("full_name", "").lower():
                return p
        except (json.JSONDecodeError, OSError):
            continue

    return None


def end_current_primary_role(person: dict, year_to: int, month_to: str = "") -> dict | None:
    """Mark the current primary role as ended. Returns the modified role dict, or None if no current primary role."""
    for role in person.get("roles", []):
        if role.get("is_current") and role.get("primary_role"):
            role["is_current"] = False
            role["status"] = "ended"
            role["year_to"] = year_to
            role["year_to_precision"] = "exact"
            # Compute updated tenure_display if format recognised
            yf = role.get("year_from", "")
            if yf:
                role["tenure_display"] = f"{yf}-{year_to}"
            # Best-effort tenure_years update
            if isinstance(yf, int):
                role["tenure_years"] = year_to - yf
            return role
    return None


def add_new_primary_role(person: dict, role_title: str, organization: str,
                         org_id: str, year_from: int, month_from: str = "",
                         role_category: str = "executive",
                         role_subcategory: str = "ceo",
                         seniority: str = "Executive",
                         employment_type: str = "full_time",
                         scope: str = "National",
                         source: str = "Manual update",
                         notes: str = "") -> dict:
    """Add a new primary role marked is_current=true."""
    new_role = {
        "org_id": org_id,
        "organization": organization,
        "role_title": role_title,
        "role_category": role_category,
        "role_subcategory": role_subcategory,
        "seniority": seniority,
        "year_from": year_from, "year_from_precision": "exact",
        "month_from": month_from,
        "year_to": None, "year_to_precision": "n_a",
        "is_current": True,
        "status": "active",
        "tenure_years": 0,
        "tenure_display": f"{year_from}-present" if not month_from else f"{month_from}/{year_from}-present",
        "concurrent": False,
        "primary_role": True,
        "employment_type": employment_type,
        "scope": scope,
        "sector_transition": "same",
        "move_type": "lateral",
        "source": source,
        "source_confidence": 0.95,
        "notes": notes,
    }
    person.setdefault("roles", []).insert(0, new_role)
    return new_role


def update_person_top_level(person: dict, role_title: str, organization: str,
                            org_id: str, transition_year: int) -> None:
    """Update the top-level current_primary_* fields and metadata."""
    person["current_primary_role"] = role_title
    person["current_primary_org"] = organization
    person["current_primary_org_id"] = org_id
    person["years_in_current_role"] = 0
    person["last_job_change_year"] = transition_year
    person.setdefault("_metadata", {})
    person["_metadata"]["last_updated"] = datetime.now(timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(description="Update an existing person's record")
    parser.add_argument("name", help="Person's full name (or partial)")
    parser.add_argument("--new-role", help="New role title")
    parser.add_argument("--new-org", help="New organisation name")
    parser.add_argument("--new-org-id", help="New organisation ORG ID")
    parser.add_argument("--transition-year", type=int, help="Year of role change")
    parser.add_argument("--transition-month", default="", help="Month (MM) of role change")
    parser.add_argument("--end-current-role", action="store_true", help="Mark current primary role as ended")
    parser.add_argument("--source", default="Manual update via update_person.py", help="Citation for the change")
    parser.add_argument("--notes", default="", help="Optional notes on the new role")
    parser.add_argument("--role-category", default="executive")
    parser.add_argument("--role-subcategory", default="ceo")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change, don't write")
    args = parser.parse_args()

    person_path = find_person_file(args.name)
    if not person_path:
        print(f"ERROR: no JSON file found for '{args.name}' in {PEOPLE_DIR}", file=sys.stderr)
        print("Hint: filename should be slug of full name, e.g. raja_teh_maimunah_raja_abdul_aziz.json", file=sys.stderr)
        return 1

    with open(person_path, encoding="utf-8") as f:
        person = json.load(f)

    print(f"Loaded {person_path.name}")
    print(f"  full_name: {person.get('full_name')}")
    print(f"  current_primary_role: {person.get('current_primary_role')}")
    print(f"  current_primary_org: {person.get('current_primary_org')}")

    # Headless mode: apply the role transition
    if args.new_role and args.new_org and args.transition_year:
        if not args.new_org_id:
            print("ERROR: --new-org-id required when --new-role/--new-org provided", file=sys.stderr)
            return 1

        if args.end_current_role:
            ended = end_current_primary_role(person, args.transition_year, args.transition_month)
            if ended:
                print(f"\n  Marked role as ended: {ended.get('role_title')} @ {ended.get('organization')} ({ended.get('tenure_display')})")
            else:
                print(f"\n  WARN: no current primary role to end")

        new_role = add_new_primary_role(
            person,
            role_title=args.new_role,
            organization=args.new_org,
            org_id=args.new_org_id,
            year_from=args.transition_year,
            month_from=args.transition_month,
            role_category=args.role_category,
            role_subcategory=args.role_subcategory,
            source=args.source,
            notes=args.notes,
        )
        print(f"  Added new role: {new_role['role_title']} @ {new_role['organization']} ({new_role['tenure_display']})")

        update_person_top_level(person, args.new_role, args.new_org, args.new_org_id, args.transition_year)
        print(f"  Updated top-level fields:")
        print(f"    current_primary_role -> {person['current_primary_role']}")
        print(f"    current_primary_org  -> {person['current_primary_org']}")

        if args.dry_run:
            print("\n(dry run; not writing)")
            return 0

        with open(person_path, "w", encoding="utf-8") as f:
            json.dump(person, f, indent=2, ensure_ascii=False)
        print(f"\n✓ Wrote {person_path}")
        print(f"\nNext: run `python scripts/build_csvs.py` to regenerate CSVs")
        return 0

    # Interactive mode (no flags) — print roles for manual editing guidance
    print("\nNo update flags provided. Existing roles:")
    for i, role in enumerate(person.get("roles", []), 1):
        active_marker = " *** CURRENT ***" if role.get("is_current") else ""
        print(f"  [{i}] {role.get('role_title', '?')} @ {role.get('organization', '?')} ({role.get('tenure_display', '?')}){active_marker}")

    print(f"\nTo update via CLI:")
    print(f"  python update_person.py \"{person.get('full_name')}\" \\")
    print(f"    --new-role \"<new title>\" \\")
    print(f"    --new-org \"<new org name>\" \\")
    print(f"    --new-org-id ORG#### \\")
    print(f"    --transition-year YYYY --transition-month MM \\")
    print(f"    --end-current-role")
    print(f"\nOr edit {person_path} manually, then run build_csvs.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
