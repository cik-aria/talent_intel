"""
detect_changes.py — Detect leadership/board changes without overwriting data.

Runs Phase 2 (people-list extraction) per company and compares the CURRENT
roster against the people we already have in the database for that org.
Read-only: it does NOT modify any profile JSON.

Produces a change report:
  NEW       — on the org's site now, but not in our DB    (joined)
  DEPARTED  — in our DB for this org, not on site now      (left / moved)
  UNCHANGED — present in both

Name matching is bin/binti + honorific insensitive (reuses the same
normalisation as the frontend search) so spelling variants don't show as
false joins/departures.

Usage:
    python scripts/detect_changes.py --type GLIC          # check all GLICs
    python scripts/detect_changes.py --batch khazanah     # one company
    python scripts/detect_changes.py --batches khazanah pnb kwsp
    python scripts/detect_changes.py --type GLIC --provider searxng
    python scripts/detect_changes.py --all                # every company (slow)

Output:
    output/changes_report.csv   (org, change_type, name, role)
    + console summary
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT       = Path(__file__).resolve().parent.parent
PEOPLE_DIR = ROOT / "people"
OUTPUT_DIR = ROOT / "output"
COMPANIES  = ROOT / "config" / "companies.csv"

sys.path.insert(0, str(Path(__file__).parent))
# Reuse the existing Phase 2 machinery + org helpers from research_company
from research_company import (
    phase2_get_people_list, phase1_ensure_website,
    load_orgs, PHASE2_MODEL,
)

HONORIFICS = {
    "tun", "tan", "sri", "dato", "datuk", "datin", "tengku", "tunku",
    "raja", "haji", "hajjah", "dr", "prof", "ir", "ts", "bin", "binti",
    "bt", "binte", "b", "yb", "ybhg", "hj", "al", "a", "p", "l",
}


def norm_name(s: str) -> str:
    """Normalise a name for comparison — strip honorifics, bin/binti, punctuation."""
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    tokens = [t for t in s.split() if t not in HONORIFICS and len(t) > 1]
    return " ".join(sorted(tokens))   # sorted → order-insensitive (Chinese names)


def load_companies(args) -> list:
    rows = list(csv.DictReader(COMPANIES.read_text(encoding="utf-8").splitlines()))
    if args.all:
        return rows
    out = []
    for r in rows:
        if args.batch and r["batch_name"] == args.batch:
            out.append(r)
        elif args.batches and r["batch_name"] in args.batches:
            out.append(r)
        elif args.type_filter and r["type"] == args.type_filter:
            out.append(r)
        elif args.cat_filter and r["category"] == args.cat_filter:
            out.append(r)
    return out


def current_people_for_batch(batch: str) -> dict:
    """Return {norm_name: (full_name, role)} for profiles tagged with this batch
    that hold a CURRENT role at the org."""
    roster = {}
    for f in PEOPLE_DIR.glob("*.json"):
        if f.name.startswith("_"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("_metadata", {}).get("batch_source") != batch:
            continue
        name = d.get("full_name", "")
        if not name:
            continue
        roster[norm_name(name)] = (name, d.get("current_primary_role", ""))
    return roster


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--batch",   default=None)
    ap.add_argument("--batches", nargs="+", default=None)
    ap.add_argument("--type",    dest="type_filter", default=None)
    ap.add_argument("--category", dest="cat_filter", default=None)
    ap.add_argument("--all",     action="store_true")
    ap.add_argument("--provider", default="gemini",
                    choices=["gemini", "searxng", "perplexity", "anthropic", "deepseek"])
    ap.add_argument("--model",   default=None)
    args = ap.parse_args()

    model = args.model or PHASE2_MODEL
    companies = load_companies(args)
    if not companies:
        print("No companies matched the filter. Use --type, --batch, --batches, or --all.")
        return 1

    print(f"Checking {len(companies)} company(ies) for leadership changes...\n")
    orgs_data = load_orgs()

    all_changes = []
    summary = []

    for i, c in enumerate(companies, 1):
        name    = c["company"]
        batch   = c["batch_name"]
        org_id  = c["org_id"]
        print(f"[{i}/{len(companies)}] {name}")

        # Get the current roster from the org (Phase 2)
        try:
            website = phase1_ensure_website(org_id, orgs_data)
            stubs = phase2_get_people_list(name, website, args.provider, model)
        except Exception as e:
            print(f"    ERROR: {e}")
            continue

        if not stubs:
            print(f"    (no people returned — skipping)")
            continue

        scanned = {}
        for s in stubs:
            nm = s.get("full_name", "")
            if nm:
                scanned[norm_name(nm)] = (nm, s.get("role_title", ""))

        existing = current_people_for_batch(batch)

        new_keys      = set(scanned) - set(existing)
        departed_keys = set(existing) - set(scanned)
        unchanged     = set(scanned) & set(existing)

        # Completeness guard: if the scan returned far fewer people than we
        # already have, it's almost certainly an INCOMPLETE scan (scraper
        # missed the full roster) — NOT a mass departure. Suppress departures
        # in that case to avoid false positives; joins are still trustworthy.
        scan_complete = len(scanned) >= max(5, 0.6 * len(existing)) if existing else True
        if not scan_complete:
            print(f"    ⚠ INCOMPLETE SCAN: only {len(scanned)} found vs {len(existing)} in DB "
                  f"— departures suppressed (scan likely missed the full roster)")
            departed_keys = set()   # don't trust departures from a thin scan

        for k in new_keys:
            nm, role = scanned[k]
            all_changes.append({"org": name, "change": "NEW", "name": nm, "role": role})
        for k in departed_keys:
            nm, role = existing[k]
            all_changes.append({"org": name, "change": "DEPARTED", "name": nm, "role": role})

        n_new, n_dep = len(new_keys), len(departed_keys)
        flag = "  ← CHANGES" if (n_new or n_dep) else ""
        print(f"    scanned {len(scanned)} | DB {len(existing)} | "
              f"+{n_new} new, -{n_dep} departed, {len(unchanged)} unchanged{flag}")
        if n_new:
            for k in new_keys:
                print(f"        🟢 NEW:      {scanned[k][0]}  ({scanned[k][1][:40]})")
        if n_dep:
            for k in departed_keys:
                print(f"        🔴 DEPARTED: {existing[k][0]}  ({existing[k][1][:40]})")

        summary.append({"org": name, "batch": batch, "new": n_new, "departed": n_dep})
        print()

    # Write report
    OUTPUT_DIR.mkdir(exist_ok=True)
    report = OUTPUT_DIR / "changes_report.csv"
    with open(report, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["org", "change", "name", "role"])
        w.writeheader()
        w.writerows(all_changes)

    # Console summary
    changed_orgs = [s for s in summary if s["new"] or s["departed"]]
    print("=" * 60)
    print(f"SUMMARY: {len(changed_orgs)}/{len(summary)} org(s) have changes")
    print(f"  Total joins:     {sum(s['new'] for s in summary)}")
    print(f"  Total departures:{sum(s['departed'] for s in summary)}")
    print(f"  Report written:  {report}")
    if changed_orgs:
        print("\nOrgs with changes (candidates for full re-pull):")
        for s in sorted(changed_orgs, key=lambda x: -(x["new"] + x["departed"])):
            print(f"    {s['batch']:<30} +{s['new']} / -{s['departed']}")
        batches = " ".join(s["batch"] for s in changed_orgs)
        print(f"\nTo re-pull changed orgs:")
        print(f"  python scripts/run_batch.py --batches {batches} --all --provider searxng")
    return 0


if __name__ == "__main__":
    sys.exit(main())
