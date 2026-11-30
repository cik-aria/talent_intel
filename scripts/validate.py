"""
validate.py — Sanity check all person JSON files

Usage:
    python validate.py
    python validate.py --batch bnm

Checks:
- Schema compliance (required fields, valid vocab values)
- Org IDs exist in registry
- No duplicate full_name across files
- Every person has at least one is_current=true role
- year_from <= year_to where both present

Returns exit code 0 if valid, 1 if errors.
"""

import sys
from pathlib import Path

# Reuse build_csvs.py's validation logic
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_csvs import (  # type: ignore
    load_schema,
    load_orgs,
    load_person_files,
    validate_person,
)


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", help="Filter by batch_source")
    args = parser.parse_args()

    schema = load_schema()
    orgs = load_orgs()
    records = load_person_files(args.batch)

    if not records:
        print("No person files to validate.")
        return 0

    all_errors = []
    names_seen = {}
    for filepath, person in records:
        errors = validate_person(filepath, person, schema, orgs)
        all_errors.extend(errors)
        name = person.get("full_name", "")
        if name in names_seen:
            all_errors.append(f"DUPLICATE full_name: '{name}' in {filepath.name} and {names_seen[name].name}")
        names_seen[name] = filepath

        # Extra check: roles year sanity
        for i, role in enumerate(person.get("roles", [])):
            yf = role.get("year_from")
            yt = role.get("year_to")
            if isinstance(yf, int) and isinstance(yt, int) and yt < yf:
                all_errors.append(f"{name} role[{i}]: year_to ({yt}) < year_from ({yf})")

    if all_errors:
        print(f"\n{len(all_errors)} error(s):")
        for e in all_errors:
            print(f"  - {e}")
        return 1

    print(f"✓ All {len(records)} person file(s) valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
