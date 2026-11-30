"""
run_batch.py — Run research for companies in config/companies.csv

Usage:
    python scripts/run_batch.py                                      # all pending
    python scripts/run_batch.py --type GLIC                          # by type
    python scripts/run_batch.py --type "Statutory Body"              # by type
    python scripts/run_batch.py --category "Banking & Finance"
    python scripts/run_batch.py --types                              # list available types
    python scripts/run_batch.py --type GLIC 5                        # first 5 pending of that type
    python scripts/run_batch.py --batch khazanah --all               # rescan one company
    python scripts/run_batch.py --batches khazanah pnb bursa --all   # rescan multiple
    python scripts/run_batch.py --dry-run                            # preview without running
"""

import argparse
import csv
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPANIES_FILE = ROOT / "config" / "companies.csv"
PEOPLE_DIR = ROOT / "people"


def get_done_batches() -> set[str]:
    done = set()
    for f in PEOPLE_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            batch = d.get("_metadata", {}).get("batch_source", "")
            if batch:
                done.add(batch)
        except Exception:
            continue
    return done


def list_types(companies: list[dict]) -> None:
    type_counts = Counter(c["type"] for c in companies if c["type"])
    cat_counts = Counter(c["category"] for c in companies if c["category"])
    print("\nAvailable --type values:")
    for t, n in sorted(type_counts.items()):
        print(f"  {t:<35} ({n} companies)")
    print("\nAvailable --category values:")
    for c, n in sorted(cat_counts.items()):
        print(f"  {c:<45} ({n} companies)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("limit", nargs="?", type=int, default=None,
                        help="Max number of companies to run")
    parser.add_argument("--type", dest="type_filter", default=None,
                        help="Filter by type (e.g. GLIC, 'Statutory Body', 'Bursa 100')")
    parser.add_argument("--category", dest="cat_filter", default=None,
                        help="Filter by category (e.g. 'Banking & Finance')")
    parser.add_argument("--types", action="store_true",
                        help="List all available types and categories")
    parser.add_argument("--batch", dest="batch_filter", default=None,
                        help="Filter by a single batch_name (e.g. khazanah)")
    parser.add_argument("--batches", dest="batch_list", nargs="+", default=None,
                        help="Filter by multiple batch names (e.g. --batches khazanah pnb bursa)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would run without executing")
    parser.add_argument("--all", action="store_true",
                        help="Include already-done companies (re-run them)")
    parser.add_argument("--phases", default=None,
                        help="Comma-separated phases to run, e.g. '1' or '2,3' (default: all)")
    args = parser.parse_args()

    companies = list(csv.DictReader(COMPANIES_FILE.read_text(encoding="utf-8").splitlines()))

    if args.types:
        list_types(companies)
        return 0

    done = get_done_batches()

    # Apply filters
    filtered = companies
    if args.type_filter:
        filtered = [c for c in filtered if c["type"].lower() == args.type_filter.lower()]
        if not filtered:
            print(f"No companies found with type '{args.type_filter}'.")
            print("Run with --types to see available values.")
            return 1

    if args.cat_filter:
        filtered = [c for c in filtered if c["category"].lower() == args.cat_filter.lower()]
        if not filtered:
            print(f"No companies found with category '{args.cat_filter}'.")
            print("Run with --types to see available values.")
            return 1

    # Batch name filter (single or multiple)
    batch_names = None
    if args.batch_list:
        batch_names = {b.lower() for b in args.batch_list}
    elif args.batch_filter:
        batch_names = {args.batch_filter.lower()}
    if batch_names:
        filtered = [c for c in filtered if c["batch_name"].lower() in batch_names]
        if not filtered:
            print(f"No companies found with batch name(s): {', '.join(batch_names)}")
            return 1
        # Batch rescans always imply --all
        args.all = True

    # Only pending unless --all
    if not args.all:
        filtered = [c for c in filtered if c["batch_name"] and c["batch_name"] not in done]

    if not filtered:
        label = f"type='{args.type_filter}'" if args.type_filter else "all"
        print(f"No pending companies for {label}. Use --all to re-run completed ones.")
        return 0

    if args.limit:
        filtered = filtered[:args.limit]

    # Summary header
    label_parts = []
    if args.type_filter:
        label_parts.append(f"type={args.type_filter}")
    if args.cat_filter:
        label_parts.append(f"category={args.cat_filter}")
    label = ", ".join(label_parts) if label_parts else "all"

    print(f"\n{len(filtered)} companies to run [{label}]:\n")
    for c in filtered:
        status = "done" if c["batch_name"] in done else "pending"
        print(f"  [{c['no']:>3}] {c['company']:<60} {c['type']:<20} -> {c['batch_name']} ({status})")

    if args.dry_run:
        print("\n(dry run — not executing)")
        return 0

    print(f"\nStarting research...\n{'='*60}\n")

    failed = []
    for i, c in enumerate(filtered, 1):
        print(f"\n[{i}/{len(filtered)}] {c['company']}  [{c['type']}]")
        print(f"{'='*60}")
        cmd = [sys.executable, str(ROOT / "scripts" / "research_company.py"),
               c["company"],
               "--batch-name", c["batch_name"],
               "--no-confirm",
               "--force-overwrite"]
        if c.get("org_id"):
            cmd += ["--org-id", c["org_id"]]
        if args.phases:
            cmd += ["--phases", args.phases]
        result = subprocess.run(cmd, cwd=str(ROOT))
        if result.returncode != 0:
            print(f"  WARN: {c['company']} failed — continuing...")
            failed.append(c["company"])

    print(f"\n{'='*60}")
    print(f"Done. {len(filtered) - len(failed)}/{len(filtered)} succeeded.")
    if failed:
        print(f"Failed ({len(failed)}): {', '.join(failed)}")

    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
