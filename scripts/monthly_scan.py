"""Monthly scrape -> ETL -> automated verification -> PocketBase load.

CIMB supports the complete pipeline. Other adapters capture only and report held/unsupported.
No human approval is required. Passing rows load independently; held rows remain staged.
One attempt per invocation. Exit 3: terminal failures; 4: retry required; 2: lock held.
See docs/DATA_PIPELINE.md before installing the prepared scheduler.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from talent_ingest.monthly_run import (
    RunLock, RunLockedError, get_or_create_run, month_key, monthly_report, pending_jobs, run_job,
)

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except ImportError:
    pass

JOBS_ROOT = ROOT / "var" / "jobs"
PB_CACHE = ROOT / "var" / "pb_cache" / "latest.json"


def refresh_pb_cache():
    result = subprocess.run(
        [sys.executable, "-m", "talent_ingest.cli", "refresh-db-cache"],
        cwd=ROOT, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"refresh-db-cache failed: {result.stderr.strip()}")


def load_active_companies():
    from talent_ingest.pocketbase import load_snapshot
    snapshot = load_snapshot(PB_CACHE)
    companies = []
    for org in snapshot["collections"]["organisations"]:
        org_id = org.get("org_id")
        name = org.get("name") or org.get("full_name")
        website = org.get("website")
        if not org_id or not name or not website:
            continue
        companies.append({
            "org_id": org_id, "company": name, "website": website,
            "leadership_url": org.get("leadership_url", ""),
        })
    return companies


CIMB_ORG_ID = "ORG00417"


def reconcile_cimb(meta: dict, org_id: str, month: str) -> dict:
    """Extract, verify and load CIMB automatically; hold verification failures."""
    from talent_ingest.deterministic import extract
    from talent_ingest.identity import review
    from talent_ingest.automated_etl import run
    extraction = extract(meta["manifest"], org_id, dry_run=False)
    review_result = review(extraction["attempt_path"], PB_CACHE, dry_run=False)
    loaded = run(review_result["review_path"])
    return {"extraction_attempt":extraction["attempt_path"],
            "review_path":review_result["review_path"],"review_summary":review_result["summary"],
            "automatic_load":loaded}


def scan_one_company(job: dict, month: str) -> dict:
    prior = job.get('result') or {}
    if prior.get('retry_required') and prior.get('reconciliation', {}).get('review_path'):
        from talent_ingest.automated_etl import run
        prior['reconciliation']['automatic_load'] = run(prior['reconciliation']['review_path'])
        prior['retry_required'] = prior['reconciliation']['automatic_load']['status'] == 'retry_required'
        return prior
    from scripts.bulk_scrape_rosters import process_cimb, process_one
    if job["org_id"] == CIMB_ORG_ID:
        meta = process_cimb(job["company"], job["website"], job["org_id"])
    else:
        meta = process_one(job["company"], job["website"], job["org_id"], job["leadership_url"])
    if meta.get("status") != "fetched":
        raise RuntimeError(f"fetch did not complete cleanly: status={meta.get('status')!r}")
    if job["org_id"] == CIMB_ORG_ID:
        meta["reconciliation"] = reconcile_cimb(meta, job["org_id"], month)
        meta["retry_required"] = meta["reconciliation"].get("automatic_load", {}).get("status") == "retry_required"
    else:
        meta["verification"] = {"status":"held", "reason":"automatic_adapter_not_supported"}
    return meta


def reconciliation_summary(run: dict) -> dict:
    """Reports reconciled vs. not-reconciled companies explicitly, so a fetch-only company is
    never mistaken for a reconciled one. 'Reconciled' means scan_one_company attached a
    'reconciliation' key -- today that is CIMB alone (see reconcile_cimb's docstring)."""
    reconciled, not_reconciled = [], []
    for job in run["jobs"].values():
        if job["status"] != "succeeded":
            continue
        (reconciled if "reconciliation" in job["result"] else not_reconciled).append(job["org_id"])
    return {
        "note": "Only CIMB (ORG00417) has a deterministic extract/review pipeline today; every "
                "other successfully fetched company is refreshed only, not reconciled against "
                "PocketBase, this pass -- see docs/DATA_PIPELINE.md item 3.",
        "reconciled_companies": sorted(reconciled),
        "not_reconciled_companies": sorted(not_reconciled),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", help="Calendar month to run, YYYY-MM (default: current month)")
    ap.add_argument("--dry-run", action="store_true",
                     help="Show which companies would be scanned; refreshes nothing, acquires no lock")
    ap.add_argument("--max-attempts", type=int, default=3)
    args = ap.parse_args(argv)

    if not os.getenv("FIRECRAWL_API_KEY"):
        print("ERROR: FIRECRAWL_API_KEY not set in .env", file=sys.stderr)
        return 1

    if args.dry_run:
        try:
            companies = load_active_companies()
        except Exception as e:
            print(f"ERROR: could not load companies from existing PB cache: {e}", file=sys.stderr)
            return 1
        print(json.dumps({"dry_run": True, "companies_with_website": len(companies)}, indent=2))
        return 0

    month = args.month or month_key()
    try:
        with RunLock(JOBS_ROOT, month):
            try:
                refresh_pb_cache()
                companies = load_active_companies()
            except Exception as e:
                print(f"ERROR: {e}", file=sys.stderr)
                return 1
            run = get_or_create_run(JOBS_ROOT, companies, month=month)
            for job in pending_jobs(run):
                run_job(JOBS_ROOT, run, job["org_id"],
                        lambda j: scan_one_company(j, month), max_attempts=args.max_attempts)
    except RunLockedError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    report = monthly_report(run)
    report["reconciliation"] = reconciliation_summary(run)
    print(json.dumps(report, indent=2))
    if report["failed_terminal"]:
        return 3
    if any(j.get('result', {}).get('reconciliation', {}).get('automatic_load', {}).get('status') == 'retry_required'
           for j in run['jobs'].values() if j.get('result')):
        return 4
    if report["failed_terminal"]:
        return 3
    if report["pending"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
