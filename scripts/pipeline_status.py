"""
pipeline_status.py — Show extraction status for all companies in config/companies.csv

Usage:
    python scripts/pipeline_status.py
    python scripts/pipeline_status.py --csv          # save to output/pipeline_status.csv
"""

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
COMPANIES_FILE = ROOT / "config" / "companies.csv"
OUTPUT_DIR = ROOT / "output"

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except ImportError:
    pass


def load_companies() -> list[dict]:
    with open(COMPANIES_FILE, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def scan_people() -> dict[str, dict]:
    """Scan people/ dir and return stats per batch_source."""
    stats: dict[str, dict] = defaultdict(lambda: {
        "persons": 0,
        "roles": 0,
        "last_extracted": "",
        "model": "",
    })

    for f in PEOPLE_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue

        batch = d.get("_metadata", {}).get("batch_source", "unknown")
        last = d.get("_metadata", {}).get("last_updated", "")
        model = d.get("_metadata", {}).get("profile_model", "")
        roles = len(d.get("roles", []))

        s = stats[batch]
        s["persons"] += 1
        s["roles"] += roles
        if last > s["last_extracted"]:
            s["last_extracted"] = last
        if model:
            s["model"] = model

    return stats


def format_date(iso: str) -> str:
    if not iso:
        return "-"
    try:
        return iso[:10]
    except Exception:
        return iso


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", action="store_true", help="Save status to output/pipeline_status.csv")
    args = parser.parse_args()

    companies = load_companies()
    stats = scan_people()

    # Build status rows
    rows = []
    total_done = 0
    for c in companies:
        batch = c["batch_name"]
        s = stats.get(batch, {})
        persons = s.get("persons", 0)
        roles = s.get("roles", 0)
        last = format_date(s.get("last_extracted", ""))
        model = s.get("model", "-")
        status = "Done" if persons > 0 else "Pending"
        if persons > 0:
            total_done += 1
        rows.append({
            "no": c["no"],
            "company": c["company"],
            "batch_name": batch,
            "industry": c["industry"],
            "category": c["category"],
            "type": c["type"],
            "status": status,
            "persons": persons,
            "roles": roles,
            "last_extracted": last,
            "model": model,
        })

    # Print table
    print(f"\n{'='*100}")
    print(f"  TALENT PIPELINE STATUS  —  {total_done}/{len(companies)} companies done")
    print(f"{'='*100}")
    print(f"  {'#':>3}  {'Company':<52}  {'Status':<8}  {'Persons':>7}  {'Roles':>6}  {'Last Extracted':<14}  {'Model'}")
    print(f"  {'-'*3}  {'-'*52}  {'-'*8}  {'-'*7}  {'-'*6}  {'-'*14}  {'-'*30}")
    for r in rows:
        flag = "+" if r["status"] == "Done" else " "
        print(f"  {flag}{r['no']:>3}  {r['company']:<52}  {r['status']:<8}  {r['persons']:>7}  {r['roles']:>6}  {r['last_extracted']:<14}  {r['model']}")

    # Untracked batches (in people/ but not in companies.csv)
    tracked = {c["batch_name"] for c in companies}
    untracked = [b for b in stats if b not in tracked]
    if untracked:
        print(f"\n  Untracked batches (in people/ but not in companies.csv):")
        for b in sorted(untracked):
            s = stats[b]
            print(f"    {b:<30}  {s['persons']} persons  {s['roles']} roles  {format_date(s['last_extracted'])}")

    print(f"\n  Total: {sum(r['persons'] for r in rows)} persons, {sum(r['roles'] for r in rows)} roles across tracked companies")
    print(f"{'='*100}\n")

    if args.csv:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUTPUT_DIR / "pipeline_status.csv"
        with open(out, "w", newline="", encoding="utf-8") as f:
            fieldnames = ["no", "company", "batch_name", "industry", "category", "type",
                          "status", "persons", "roles", "last_extracted", "model"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        print(f"  [saved] {out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
