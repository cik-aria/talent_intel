"""Export thin person records as a research worklist, grouped by organisation.

People whose data_quality is low, researched or unrated have little beyond their name and
roles. This writes the list a researcher works from: one batch file per ~100 people,
companies kept whole so one leadership page or annual report covers everyone from that
company. Board/chair/CEO holders at tracked organisations come first.

Reads the latest PocketBase snapshot (var/pb_cache/latest.json, written by build_data.py).
Output (personal data, git-ignored): var/enrich_<YYYYMM>/worklist.csv and batches/*.json.
Nothing is written to PocketBase.

Usage:
    python scripts/export_enrichment_worklist.py [--batch-size 100] [--out var/enrich_202610]
"""
import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.pocketbase import load_snapshot, people_by_id

THIN = ("low", "researched", "")
FIELDS = ("estimated_age", "gender", "nationality", "education_summary", "key_qualifications",
          "years_total_experience")
TOP_WORDS = ("chairman", "chairwoman", "chief executive", "ceo", "managing director", "president")


def is_top(role):
    title = (role.get("role_title") or "").lower()
    return role.get("role_category") == "board" or any(w in title for w in TOP_WORDS)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--batch-size", type=int, default=100)
    ap.add_argument("--out", type=Path, default=ROOT / "var" / f"enrich_{datetime.now():%Y%m}")
    args = ap.parse_args(argv)

    snapshot = load_snapshot(ROOT / "var" / "pb_cache" / "latest.json")
    orgs = {o["org_id"]: o for o in snapshot["collections"]["organisations"] if o.get("org_id")}
    people = [p for p in people_by_id(snapshot).values()
              if not p.get("merged_into") and (p.get("data_quality") or "") in THIN]

    companies = defaultdict(lambda: {"people": [], "top": 0})
    rows = []
    for p in people:
        current = [r for r in (p.get("roles") or []) if r.get("is_current")]
        tracked = [r for r in current if r.get("org_id") in orgs]
        primary = next((r for r in tracked if is_top(r)), None) or (tracked[0] if tracked else (current[0] if current else {}))
        priority = 1 if primary and primary in tracked and is_top(primary) else 2 if tracked else 3
        key = primary.get("org_id") or "name:" + (primary.get("organization") or p.get("current_primary_org") or "(no current role)")
        entry = {
            "person_id": p["id"], "slug": p.get("slug"), "full_name": p.get("full_name"),
            "honorifics": p.get("honorifics") or "", "priority": priority,
            "current_roles": [{"role_title": r.get("role_title"), "organization": r.get("organization"),
                               "org_id": r.get("org_id") or "", "source_url": r.get("source") or ""} for r in current],
            "missing": [f for f in FIELDS if not p.get(f)] + ([] if any(not r.get("is_current") for r in p.get("roles") or [])
                                                                else ["career_history"]),
        }
        companies[key]["people"].append(entry)
        companies[key]["top"] += priority == 1
        rows.append((key, entry))

    def company_info(key):
        org = orgs.get(key, {})
        urls = sorted({r["source_url"] for e in companies[key]["people"] for r in e["current_roles"]
                       if r["source_url"].startswith("http")})
        return {"org_id": key if key in orgs else "", "name": org.get("full_name") or org.get("name") or key.removeprefix("name:"),
                "website": org.get("website") or "", "leadership_url": org.get("leadership_url") or "",
                "known_source_urls": urls}

    # Companies with the most board/chair/CEO holders first; people within a company by priority, name.
    order = sorted(companies, key=lambda k: (min(e["priority"] for e in companies[k]["people"]),
                                             -companies[k]["top"], -len(companies[k]["people"]), k))
    batches, current_batch, count = [], [], 0
    for key in order:
        members = sorted(companies[key]["people"], key=lambda e: (e["priority"], e["full_name"] or ""))
        if current_batch and count + len(members) > args.batch_size:
            batches.append(current_batch)
            current_batch, count = [], 0
        current_batch.append({**company_info(key), "people": members})
        count += len(members)
    if current_batch:
        batches.append(current_batch)

    out = args.out
    (out / "batches").mkdir(parents=True, exist_ok=True)
    (out / "results").mkdir(exist_ok=True)
    batch_of = {}
    for i, batch in enumerate(batches, 1):
        name = f"batch-{i:03d}"
        (out / "batches" / f"{name}.json").write_text(
            json.dumps({"batch": name, "companies": batch}, ensure_ascii=False, indent=1), encoding="utf-8")
        for company in batch:
            for e in company["people"]:
                batch_of[e["person_id"]] = (name, company["name"])

    with open(out / "worklist.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["batch", "priority", "person_id", "slug", "full_name", "honorifics", "company",
                    "current_roles", "missing", "known_source_urls"])
        for key, e in sorted(rows, key=lambda r: (batch_of[r[1]["person_id"]][0], r[1]["priority"], r[1]["full_name"] or "")):
            w.writerow([batch_of[e["person_id"]][0], e["priority"], e["person_id"], e["slug"], e["full_name"],
                        e["honorifics"], batch_of[e["person_id"]][1],
                        "; ".join(f"{r['role_title']} @ {r['organization']}" for r in e["current_roles"]),
                        ", ".join(e["missing"]),
                        " ".join(sorted({r["source_url"] for r in e["current_roles"] if r["source_url"].startswith("http")}))])

    by_priority = defaultdict(int)
    for _, e in rows:
        by_priority[e["priority"]] += 1
    print(f"{len(rows)} people, {len(companies)} companies, {len(batches)} batches -> {out}")
    print("priority 1 (board/chair/CEO at tracked org):", by_priority[1],
          "| 2 (other role at tracked org):", by_priority[2], "| 3 (untracked / no current role):", by_priority[3])


if __name__ == "__main__":
    raise SystemExit(main())
