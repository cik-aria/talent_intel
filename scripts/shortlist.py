"""
shortlist.py — Manage named shortlists of people from the talent pipeline

Usage:
    python scripts/shortlist.py --list                              # show all shortlists
    python scripts/shortlist.py --create "CFO Candidates Q2"       # create new shortlist
    python scripts/shortlist.py --show "CFO Candidates Q2"         # show members
    python scripts/shortlist.py --search "CFO" --in "CFO Candidates Q2"  # search + add interactively
    python scripts/shortlist.py --add "CFO Candidates Q2" --person "amirul_feisal_wan_zahir"
    python scripts/shortlist.py --remove "CFO Candidates Q2" --person "amirul_feisal_wan_zahir"
    python scripts/shortlist.py --export "CFO Candidates Q2"       # export to CSV
    python scripts/shortlist.py --delete "CFO Candidates Q2"       # delete shortlist
    python scripts/shortlist.py --pick "CFO Candidates Q2"         # interactive pick mode
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
SHORTLISTS_FILE = ROOT / "shortlists" / "shortlists.json"


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def load_shortlists() -> dict:
    if SHORTLISTS_FILE.exists():
        return json.loads(SHORTLISTS_FILE.read_text(encoding="utf-8"))
    return {"shortlists": {}}


def save_shortlists(data: dict) -> None:
    SHORTLISTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SHORTLISTS_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_all_people() -> list[dict]:
    people = []
    for f in sorted(PEOPLE_DIR.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            d["_slug"] = f.stem
            people.append(d)
        except Exception:
            continue
    return people


def get_shortlist(data: dict, name: str) -> dict | None:
    return data["shortlists"].get(name)


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def fmt_person(p: dict, index: int | None = None) -> str:
    prefix = f"  [{index:>3}] " if index is not None else "  "
    name = p.get("full_name", p.get("_slug", "?"))
    hon  = p.get("name_honorifics", "")
    role = p.get("current_primary_role", "")[:50]
    org  = p.get("current_primary_org", "")[:40]
    risk = p.get("risk_profile", {}).get("risk_level", "")
    risk_tag = f" [{risk}]" if risk and risk not in ("None", "") else ""
    display_name = f"{hon} {name}".strip() if hon else name
    return f"{prefix}{display_name:<40} {role:<52} {org:<42}{risk_tag}"


def print_shortlist_summary(data: dict) -> None:
    sl = data["shortlists"]
    if not sl:
        print("  No shortlists yet. Create one with --create \"Name\"")
        return
    print(f"\n  {'#':<4} {'Name':<40} {'Members':<8} {'Created':<18} {'Updated'}")
    print(f"  {'-'*4} {'-'*40} {'-'*8} {'-'*18} {'-'*18}")
    for i, (name, info) in enumerate(sorted(sl.items()), 1):
        members = len(info.get("members", []))
        created = info.get("created_at", "")[:16]
        updated = info.get("updated_at", "")[:16]
        print(f"  {i:<4} {name:<40} {members:<8} {created:<18} {updated}")
    print()


# ---------------------------------------------------------------------------
# Core operations
# ---------------------------------------------------------------------------

def cmd_list(data: dict) -> None:
    print("\n=== Shortlists ===")
    print_shortlist_summary(data)


def cmd_create(data: dict, name: str, description: str = "") -> None:
    if name in data["shortlists"]:
        print(f"  Shortlist '{name}' already exists.")
        return
    data["shortlists"][name] = {
        "name": name,
        "description": description,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "members": [],
    }
    save_shortlists(data)
    print(f"  [created] '{name}'")


def cmd_show(data: dict, name: str, all_people: list[dict]) -> None:
    sl = get_shortlist(data, name)
    if not sl:
        print(f"  Shortlist '{name}' not found.")
        return

    members = sl.get("members", [])
    print(f"\n=== {name} ===")
    if sl.get("description"):
        print(f"  {sl['description']}")
    print(f"  {len(members)} member(s)  |  created {sl.get('created_at','')}  |  updated {sl.get('updated_at','')}\n")

    if not members:
        print("  (empty)")
        return

    slug_map = {p["_slug"]: p for p in all_people}
    print(f"  {'#':<4} {'Name':<40} {'Role':<52} {'Organisation':<42} Risk")
    print(f"  {'-'*4} {'-'*40} {'-'*52} {'-'*42} {'-'*6}")
    for i, slug in enumerate(members, 1):
        p = slug_map.get(slug)
        if p:
            print(fmt_person(p, i))
        else:
            print(f"  [{i:>3}] {slug} (not found)")
    print()


def cmd_add(data: dict, name: str, slug: str) -> None:
    if name not in data["shortlists"]:
        print(f"  Shortlist '{name}' not found. Create it first with --create.")
        return
    members = data["shortlists"][name]["members"]
    if slug in members:
        print(f"  '{slug}' is already in '{name}'.")
        return
    members.append(slug)
    data["shortlists"][name]["updated_at"] = now_iso()
    save_shortlists(data)
    print(f"  [added] {slug} -> '{name}'")


def cmd_remove(data: dict, name: str, slug: str) -> None:
    sl = get_shortlist(data, name)
    if not sl:
        print(f"  Shortlist '{name}' not found.")
        return
    members = sl["members"]
    if slug not in members:
        print(f"  '{slug}' is not in '{name}'.")
        return
    members.remove(slug)
    sl["updated_at"] = now_iso()
    save_shortlists(data)
    print(f"  [removed] {slug} from '{name}'")


def cmd_delete(data: dict, name: str) -> None:
    if name not in data["shortlists"]:
        print(f"  Shortlist '{name}' not found.")
        return
    ans = input(f"  Delete '{name}' ({len(data['shortlists'][name]['members'])} members)? [y/N] ").strip().lower()
    if ans != "y":
        print("  Cancelled.")
        return
    del data["shortlists"][name]
    save_shortlists(data)
    print(f"  [deleted] '{name}'")


def cmd_export(data: dict, name: str, all_people: list[dict]) -> None:
    sl = get_shortlist(data, name)
    if not sl:
        print(f"  Shortlist '{name}' not found.")
        return
    members = sl.get("members", [])
    if not members:
        print("  Shortlist is empty.")
        return

    slug_map = {p["_slug"]: p for p in all_people}
    safe_name = re.sub(r"[^\w\s-]", "", name).strip().replace(" ", "_").lower()
    out_path = ROOT / "output" / f"shortlist_{safe_name}.csv"

    fields = [
        "full_name", "name_honorifics", "gender", "estimated_age", "nationality",
        "current_primary_role", "current_primary_org", "career_stage",
        "years_total_experience", "industry_experience", "education_summary",
        "key_qualifications", "core_skills", "languages", "notable_achievements",
        "availability_signal", "public_presence_level", "source_linkedin",
        "risk_level", "risk_notes",
    ]

    rows = []
    for slug in members:
        p = slug_map.get(slug, {})
        risk = p.get("risk_profile", {})
        row = {f: p.get(f, "") for f in fields}
        row["risk_level"] = risk.get("risk_level", "")
        row["risk_notes"] = risk.get("risk_notes", "")
        rows.append(row)

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    print(f"  [exported] {out_path} ({len(rows)} people)")


def cmd_search(query: str, all_people: list[dict], limit: int = 30) -> list[dict]:
    """Search people by name, role, org, sector — return matches."""
    q = query.lower()
    results = []
    for p in all_people:
        haystack = " ".join([
            p.get("full_name") or "",
            p.get("current_primary_role") or "",
            p.get("current_primary_org") or "",
            p.get("career_stage") or "",
            p.get("industry_experience") or "",
            p.get("key_qualifications") or "",
        ]).lower()
        if q in haystack:
            results.append(p)
        if len(results) >= limit:
            break
    return results


def cmd_pick(data: dict, name: str, all_people: list[dict]) -> None:
    """Interactive pick mode — search people and add them to a shortlist."""
    if name not in data["shortlists"]:
        ans = input(f"  Shortlist '{name}' not found. Create it? [y/N] ").strip().lower()
        if ans != "y":
            return
        cmd_create(data, name)
        data = load_shortlists()

    print(f"\n=== Interactive Pick — '{name}' ===")
    print("  Search by name, role, org, or sector. Type 'done' to finish.\n")

    while True:
        query = input("  Search: ").strip()
        if query.lower() in ("done", "exit", "quit", ""):
            break

        results = cmd_search(query, all_people, limit=20)
        if not results:
            print("  No matches found.\n")
            continue

        print(f"\n  Found {len(results)} match(es):\n")
        print(f"  {'#':<4} {'Name':<40} {'Role':<52} {'Organisation'}")
        print(f"  {'-'*4} {'-'*40} {'-'*52} {'-'*40}")
        for i, p in enumerate(results, 1):
            print(fmt_person(p, i))
        print()

        selection = input("  Enter number(s) to add (e.g. 1 3 5), or Enter to skip: ").strip()
        if not selection:
            continue

        members = data["shortlists"][name]["members"]
        added = 0
        for token in selection.split():
            try:
                idx = int(token) - 1
                if 0 <= idx < len(results):
                    slug = results[idx]["_slug"]
                    if slug not in members:
                        members.append(slug)
                        fname = results[idx].get("full_name", slug)
                        print(f"  [+] {fname}")
                        added += 1
                    else:
                        print(f"  [=] {results[idx].get('full_name', slug)} already in list")
            except ValueError:
                pass

        if added:
            data["shortlists"][name]["updated_at"] = now_iso()
            save_shortlists(data)
        print()

    cmd_show(data, name, all_people)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Talent Intelligence Shortlist Manager")
    parser.add_argument("--list",    action="store_true",  help="List all shortlists")
    parser.add_argument("--create",  metavar="NAME",        help="Create a new shortlist")
    parser.add_argument("--desc",    metavar="DESC",        help="Description for --create")
    parser.add_argument("--show",    metavar="NAME",        help="Show members of a shortlist")
    parser.add_argument("--add",     metavar="NAME",        help="Shortlist to add person to")
    parser.add_argument("--remove",  metavar="NAME",        help="Shortlist to remove person from")
    parser.add_argument("--person",  metavar="SLUG",        help="Person slug for --add / --remove")
    parser.add_argument("--delete",  metavar="NAME",        help="Delete a shortlist")
    parser.add_argument("--export",  metavar="NAME",        help="Export shortlist to CSV")
    parser.add_argument("--search",  metavar="QUERY",       help="Search people (prints results)")
    parser.add_argument("--pick",    metavar="NAME",        help="Interactive pick mode for a shortlist")
    args = parser.parse_args()

    data = load_shortlists()

    if args.list:
        cmd_list(data)

    elif args.create:
        cmd_create(data, args.create, args.desc or "")

    elif args.show:
        people = load_all_people()
        cmd_show(data, args.show, people)

    elif args.add:
        if not args.person:
            print("  --person SLUG required with --add")
            return 1
        cmd_add(data, args.add, args.person)

    elif args.remove:
        if not args.person:
            print("  --person SLUG required with --remove")
            return 1
        cmd_remove(data, args.remove, args.person)

    elif args.delete:
        cmd_delete(data, args.delete)

    elif args.export:
        people = load_all_people()
        cmd_export(data, args.export, people)

    elif args.search:
        people = load_all_people()
        results = cmd_search(args.search, people, limit=30)
        if not results:
            print("  No matches found.")
        else:
            print(f"\n  {len(results)} result(s) for '{args.search}':\n")
            print(f"  {'Slug':<40} {'Name':<40} {'Role':<50} Organisation")
            print(f"  {'-'*40} {'-'*40} {'-'*50} {'-'*40}")
            for p in results:
                slug = p.get("_slug", "")
                name = p.get("full_name", "")
                role = p.get("current_primary_role", "")[:50]
                org  = p.get("current_primary_org", "")[:40]
                print(f"  {slug:<40} {name:<40} {role:<50} {org}")
        print()

    elif args.pick:
        people = load_all_people()
        cmd_pick(data, args.pick, people)

    else:
        parser.print_help()

    return 0


if __name__ == "__main__":
    sys.exit(main())
