"""
merge_cross_batch_roles.py — Detect and fix profiles with missing concurrent roles.

Problem: when a person holds roles at multiple orgs (e.g. Khazanah exec +
MAHB board member), re-pulling one org batch may overwrite their profile
and lose the concurrent role from the other org.

Detection strategy:
  1. For each profile, check whether other batch stubs reference the same
     person (by matching full_name substring)
  2. If a stub's org role is NOT in the person's current roles → flag as missing
  3. Optionally auto-add the missing role with low confidence for review

Usage:
    python scripts/merge_cross_batch_roles.py            # scan + report missing
    python scripts/merge_cross_batch_roles.py --fix      # scan + auto-add missing roles
    python scripts/merge_cross_batch_roles.py --fix --slug hisham_hamdan

The --fix flag adds the missing role to the JSON with:
    source: "cross_batch_merge"
    source_confidence: 0.7
    is_current: True

Always run after --fix:
    python scripts/build_relationships.py
    python build_data.py
    git add people/ public/ && git commit -m 'Merge cross-batch roles'
"""

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT       = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
OUTPUT_DIR = ROOT / "output"

HONORIFICS_STOP = {
    "tun", "tan", "sri", "dato", "datuk", "datin", "tengku", "tunku",
    "raja", "haji", "hajjah", "dr", "prof", "ir", "ts", "bin", "binti",
    "yb", "ybhg", "al", "a", "p", "l",
}

ROLE_SENIORITY = {
    "group ceo": 100, "chief executive": 100, "ceo": 100,
    "managing director": 95, "group managing director": 95,
    "director general": 90, "chairman": 92,
    "chief investment": 88, "chief financial": 85, "cfo": 85,
    "chief operating": 85, "coo": 85, "chief technology": 82,
    "chief information": 80, "cio": 80,
    "chief human capital": 78, "chief strategy": 78,
    "executive director": 75, "head,": 70, "head of": 70,
    "senior vice president": 72, "vice president": 65,
    "senior director": 62, "director": 55,
    "non-executive": 40, "independent": 38,
    "senior general manager": 68, "general manager": 60,
}


def seniority(role_title: str) -> int:
    t = (role_title or "").lower()
    for kw, score in ROLE_SENIORITY.items():
        if kw in t:
            return score
    return 30


def name_tokens(name: str) -> set:
    return {t.lower() for t in name.split()
            if t.lower() not in HONORIFICS_STOP and len(t) > 2}


def names_match(a: str, b: str) -> bool:
    """True if at least 2 significant tokens are shared."""
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) >= min(2, min(len(ta), len(tb)))


def load_stubs() -> dict:
    """Return {batch_name: [{full_name, role_title, org_name}, ...]}."""
    result = {}
    for f in sorted(OUTPUT_DIR.glob("_stubs_*.json")):
        batch = f.stem.replace("_stubs_", "")
        try:
            stubs = json.loads(f.read_text(encoding="utf-8"))
            result[batch] = stubs
        except Exception:
            continue
    return result


def load_profiles() -> dict:
    """Return {slug: data_dict}."""
    profiles = {}
    for f in sorted(PEOPLE_DIR.glob("*.json")):
        if f.name.startswith("_"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            profiles[f.stem] = d
        except Exception:
            continue
    return profiles


def current_orgs(profile: dict) -> set:
    """Set of org names (lowercased) for current roles in the profile."""
    return {
        (r.get("organization") or "").lower().strip()
        for r in profile.get("roles", [])
        if r.get("is_current")
    }


def find_missing(profiles: dict, stubs: dict) -> list:
    """
    Returns list of:
      {slug, name, profile_primary_org, missing_org, missing_role, batch}
    """
    missing = []
    # Build a name -> slug index for quick lookup
    name_to_slug = {d.get("full_name", ""): slug
                    for slug, d in profiles.items() if d.get("full_name")}

    for batch, batch_stubs in stubs.items():
        for stub in batch_stubs:
            stub_name = stub.get("full_name", "")
            stub_role = stub.get("role_title", "")
            stub_org  = (stub.get("organization", "") or
                         # stubs may not have org explicitly, infer from batch
                         "")
            if not stub_name:
                continue

            # Find the canonical profile for this stub
            canon_slug = None
            for pname, pslug in name_to_slug.items():
                if names_match(stub_name, pname):
                    canon_slug = pslug
                    break
            if not canon_slug:
                continue

            profile = profiles[canon_slug]
            profile_batch = profile.get("_metadata", {}).get("batch_source", "")

            # Skip if they're already in this batch (no cross-batch issue)
            if profile_batch == batch:
                continue

            # Check if the stub's org is already in the profile's current roles
            # We don't have stub_org explicitly, so use the batch companies.csv
            # as a fallback — just check if any current role org matches the batch
            has_batch_role = any(
                batch in (r.get("_batch_hint", "") or "")
                or (batch in (r.get("organization", "") or "").lower())
                for r in profile.get("roles", [])
            )
            # Simpler check: do any current roles come from a different primary org
            # than what the stub implies?
            stub_org_norm = stub_org.lower().strip()
            profile_current_orgs = current_orgs(profile)

            if stub_org_norm and stub_org_norm not in profile_current_orgs:
                missing.append({
                    "slug":                canon_slug,
                    "name":                profile.get("full_name", stub_name),
                    "profile_primary_org": profile.get("current_primary_org", ""),
                    "missing_org":         stub_org or f"(from batch: {batch})",
                    "missing_role":        stub_role,
                    "batch":               batch,
                })

    return missing


def build_org_from_batch(batch: str) -> str:
    """Best-effort: map batch name to full org name from companies.csv."""
    try:
        import csv
        companies_file = ROOT / "config" / "companies.csv"
        with open(companies_file, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("batch_name", "").lower() == batch.lower():
                    return row.get("company", "")
    except Exception:
        pass
    return ""


def add_role_to_profile(profile: dict, org: str, role_title: str,
                        batch: str) -> bool:
    """Add a missing concurrent role to the profile. Returns True if added."""
    org_lower = org.lower().strip()
    existing = {
        (r.get("organization") or "").lower().strip()
        for r in profile.get("roles", [])
        if r.get("is_current")
    }
    if org_lower in existing:
        return False

    new_role = {
        "org_id":              "",
        "organization":        org,
        "role_title":          role_title,
        "role_category":       "board",
        "role_subcategory":    "non_executive_director",
        "seniority":           "Board",
        "year_from":           None,
        "year_from_precision": "unknown",
        "month_from":          None,
        "year_to":             None,
        "year_to_precision":   "n_a",
        "is_current":          True,
        "status":              "active",
        "tenure_years":        None,
        "tenure_display":      "current",
        "concurrent":          True,
        "primary_role":        False,
        "employment_type":     "non_executive",
        "scope":               "National",
        "sector_transition":   "adjacent",
        "move_type":           "concurrent_appointment",
        "source":              "cross_batch_merge",
        "source_confidence":   0.7,
        "notes":               f"Auto-detected from {batch} batch stub — verify",
    }

    profile.setdefault("roles", []).append(new_role)
    # Re-sort: current first
    profile["roles"].sort(key=lambda r: (
        not r.get("is_current", False),
        -seniority(r.get("role_title", "")),
    ))
    # Update board count
    profile["num_current_boards"] = sum(
        1 for r in profile["roles"]
        if r.get("is_current") and r.get("role_category") == "board"
    )
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fix",     action="store_true",
                    help="Auto-add missing concurrent roles (source_confidence=0.7)")
    ap.add_argument("--slug",    default="",
                    help="Only process this specific profile slug")
    ap.add_argument("--batch",   default="",
                    help="Only check stubs from this specific batch")
    args = ap.parse_args()

    print("Loading profiles and stubs...")
    profiles = load_profiles()
    all_stubs = load_stubs()

    if args.batch:
        all_stubs = {k: v for k, v in all_stubs.items() if k == args.batch}

    # Enrich stubs with full org name from companies.csv
    org_by_batch = {}
    for batch in all_stubs:
        org_by_batch[batch] = build_org_from_batch(batch)

    for batch, stubs in all_stubs.items():
        org_name = org_by_batch.get(batch, "")
        for stub in stubs:
            if not stub.get("organization") and org_name:
                stub["organization"] = org_name

    print(f"  {len(profiles)} profiles  |  {len(all_stubs)} batch stubs files")
    print()

    # Detect missing
    candidates = find_missing(profiles, all_stubs)

    if args.slug:
        candidates = [c for c in candidates if c["slug"] == args.slug]

    if not candidates:
        print("No missing cross-batch roles detected.")
        return 0

    print(f"{'DETECTED (dry run)' if not args.fix else 'FIXING'}: "
          f"{len(candidates)} missing cross-batch role(s)\n")

    fixed = 0
    for c in candidates:
        print(f"  {c['name']} ({c['slug']})")
        print(f"    primary org:  {c['profile_primary_org'][:50]}")
        print(f"    missing role: {c['missing_role']} @ {c['missing_org'][:50]}")
        print(f"    from batch:   {c['batch']}")

        if args.fix:
            p = profiles[c["slug"]]
            added = add_role_to_profile(p, c["missing_org"],
                                        c["missing_role"], c["batch"])
            if added:
                f = PEOPLE_DIR / f"{c['slug']}.json"
                f.write_text(json.dumps(p, indent=2, ensure_ascii=False),
                             encoding="utf-8")
                print("    -> ADDED")
                fixed += 1
            else:
                print("    -> already present, skipped")
        print()

    if args.fix:
        print(f"Fixed: {fixed}/{len(candidates)}")
        if fixed:
            print("\nRun next:")
            print("  python scripts/build_relationships.py")
            print("  python build_data.py")
            print("  git add people/ public/ && git commit -m 'Merge cross-batch roles'")
    else:
        print(f"Found: {len(candidates)} gaps. Run with --fix to auto-add them.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
