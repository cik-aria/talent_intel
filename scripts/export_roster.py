"""
export_roster.py — Export a people-by-company roster to CSV.

For each target organisation, emits one row per (person, role-at-that-org),
current and past, reading the site's canonical dataset (public/data.json).

Columns: company_id, company_name, role, name, status, data_as_at

Usage:
    python scripts/export_roster.py                 # default: Khazanah + PNMB
    python scripts/export_roster.py --org ORG00401 --org ORG00809
    python scripts/export_roster.py --out output/roster.csv
"""

import argparse
import csv
import json
import re
from datetime import date
from pathlib import Path

ROOT      = Path(__file__).resolve().parent.parent
DATA_JSON = ROOT / "public" / "data.json"
ORGS_FILE = ROOT / "orgs" / "orgs.json"
COMPANIES_CSV = ROOT / "config" / "companies.csv"

# Default targets: (org_id, canonical display name, match keyword in role org names)
DEFAULT_TARGETS = [
    ("ORG00401", "Khazanah Nasional Berhad", "khazanah"),
    ("ORG00809", "Percetakan Nasional Malaysia Berhad (PNMB)", "percetakan nasional"),
]


def _org_name(org_id: str) -> str:
    try:
        orgs = json.loads(ORGS_FILE.read_text(encoding="utf-8"))
        orgs = orgs.get("organisations", orgs)
        v = orgs.get(org_id, {})
        return v.get("full_name") or v.get("name") or org_id
    except Exception:
        return org_id


def _as_at(person: dict) -> str:
    """Date the person's data was last refreshed (YYYY-MM-DD), else today."""
    lu = person.get("last_updated") or person.get("profiled_date") or ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", lu)
    return m.group(1) if m else date.today().isoformat()


def load_all_targets() -> list:
    """Every company in config/companies.csv that has an org_id."""
    targets = []
    with open(COMPANIES_CSV, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            oid = (row.get("org_id") or "").strip()
            name = (row.get("company") or row.get("company_name") or "").strip()
            if oid:
                targets.append((oid, name, ""))
    return targets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--org", action="append", default=[],
                    help="org_id to export (repeatable). Defaults to Khazanah + PNMB.")
    ap.add_argument("--all", action="store_true",
                    help="Export every company in config/companies.csv.")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.all:
        targets = load_all_targets()
        default_out = ROOT / "output" / "roster_all_companies.csv"
    elif args.org:
        targets = [(oid, _org_name(oid), "") for oid in args.org]
        default_out = ROOT / "output" / "roster_khazanah_pnmb.csv"
    else:
        targets = DEFAULT_TARGETS
        default_out = ROOT / "output" / "roster_khazanah_pnmb.csv"
    args.out = args.out or str(default_out)

    data = json.loads(DATA_JSON.read_text(encoding="utf-8"))
    people = data.get("people", [])
    print(f"Loaded {len(people)} people from data.json")

    def _norm(s):
        return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

    rows = []
    for oid, cname, kw in targets:
        # Exact match on org_id or normalised org name — NOT a substring, so
        # related-but-separate entities (e.g. "Khazanah Research Institute",
        # "Yayasan Khazanah") are not pulled into the parent company's roster.
        cname_norm = _norm(cname)
        kw_norm = _norm(kw)
        n = 0
        for p in people:
            as_at = _as_at(p)
            for r in p.get("roles", []):
                org_norm = _norm(r.get("organization") or "")
                rid = (r.get("org_id") or "").strip()
                matched = (rid == oid) or (org_norm == cname_norm) or (kw_norm and org_norm == kw_norm)
                if not matched:
                    continue
                rows.append({
                    "company_id":   oid,
                    "company_name": cname,
                    "role":         r.get("role_title", "").strip(),
                    "name":         p.get("full_name", "").strip(),
                    "status":       "Current" if r.get("is_current") else "Past",
                    "data_as_at":   as_at,
                })
                n += 1
        print(f"  {cname} ({oid}): {n} role rows")

    # Sort: company, Current before Past, then name
    rows.sort(key=lambda x: (x["company_name"], x["status"] != "Current", x["name"].lower()))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["company_id", "company_name", "role",
                                          "name", "status", "data_as_at"])
        w.writeheader()
        w.writerows(rows)
    print(f"\nWrote {out_path}  ({len(rows)} rows)")


if __name__ == "__main__":
    main()
