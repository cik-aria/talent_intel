"""Audit selected-company offline capture readiness without network or database writes."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import atomic_json, load_snapshot as load_capture, parse_timestamp
from talent_ingest.coverage import parse_inventory, reconcile_scope
from talent_ingest.local_rosters import extract_local
from talent_ingest.pocketbase import load_snapshot as load_pb_snapshot


def selected_org_ids(inventory, organisations):
    plan = reconcile_scope(inventory, organisations)
    selected = [row["org_id"] for row in plan["rows"] if row["selected"]]
    if any(not value for value in selected) or len(selected) != len(set(selected)):
        raise ValueError("selected scope requires unique canonical org_id values")
    return plan, sorted(selected)


def classify_capture(path, *, now):
    try:
        bundle = load_capture(path, now=now, require_fresh=False, allow_partial=False)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        lowered = str(exc).lower()
        if "hash" in lowered or "size mismatch" in lowered:
            status = "checksum_invalid"
        elif "future" in lowered:
            status = "future_timestamp"
        else:
            status = "invalid_capture"
        return {"status": status, "reason": reason}
    observed = min(parse_timestamp(page["fetched_at"]) for page in bundle["pages"])
    age_hours = (now - observed).total_seconds() / 3600
    return {
        "status": "fresh" if 0 <= age_hours <= 24 else "stale",
        "observed_at": bundle["observed_at"],
        "age_hours": round(age_hours, 3),
        "manifest": str(Path(path).resolve()),
        "page_count": len(bundle["pages"]),
    }


def latest_fetched_manifests(root, selected):
    latest = {}
    malformed = 0
    for path in (root / "var" / "ingestion" / "runs").glob("*/manifest.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("manifest JSON must be an object")
        except Exception:
            malformed += 1
            continue
        org_id = data.get("org_id")
        if org_id not in selected or data.get("status") != "fetched":
            continue
        prior = latest.get(org_id)
        if prior is None or data.get("created_at", "") > prior[0].get("created_at", ""):
            latest[org_id] = (data, path)
    return latest, malformed


def safe_detail_key(org_id):
    return hashlib.sha256(("offline-readiness:" + org_id).encode("utf-8")).hexdigest()[:20]


def audit(root=ROOT):
    root = Path(root).resolve()
    now = datetime.now(timezone.utc)
    snapshot = load_pb_snapshot(root / "var" / "pb_cache" / "latest.json")
    required = {"people", "organisations", "deletions"}
    collections = snapshot.get("collections")
    if not isinstance(collections, dict) or not required <= set(collections):
        raise ValueError("PocketBase snapshot missing required collections")
    inventory = parse_inventory(
        (root / "docs" / "plans" / "2026-09-20-company-coverage-inventory.md").read_text(encoding="utf-8-sig")
    )
    plan, selected = selected_org_ids(inventory, collections["organisations"])
    latest, malformed = latest_fetched_manifests(root, set(selected))
    output_root = root / "var" / "offline_refresh"
    detail_root = output_root / "companies"
    statuses = Counter()
    processed = Counter()
    details = []
    for org_id in selected:
        item = {"org_id": org_id}
        if org_id not in latest:
            item.update(status="missing_capture", processed="not_attempted")
        else:
            item.update(classify_capture(latest[org_id][1], now=now))
            if item["status"] == "fresh":
                try:
                    extraction = extract_local(latest[org_id][1], org_id)
                    isolated = detail_root / safe_detail_key(org_id) / "extraction.json"
                    atomic_json(isolated, extraction)
                    item.update(processed=extraction.get("status", "unknown"), isolated_result=str(isolated))
                except Exception as exc:
                    item.update(processed="held", process_reason=f"{type(exc).__name__}: {exc}")
            else:
                item["processed"] = "not_eligible_current"
        statuses[item["status"]] += 1
        processed[item["processed"]] += 1
        atomic_json(detail_root / safe_detail_key(org_id) / "readiness.json", item)
        details.append(item)
    categories = (
        "fresh", "stale", "checksum_invalid", "future_timestamp",
        "invalid_capture", "missing_capture",
    )
    report = {
        "schema_version": 1,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "mode": "offline_readiness_only",
        "network_calls": 0,
        "paid_provider_calls": 0,
        "database_writes": 0,
        "pb_snapshot_sha256": snapshot["sha256"],
        "pb_snapshot_fetched_at": snapshot["fetched_at"],
        "inventory_policy_fingerprint": plan["policy_fingerprint"],
        "inventory_label": "historical provisional administrative seed; not current PB-owned membership",
        "capture_freshness_gate_hours": 24,
        "current_fact_validity_days": 30,
        "current_fact_validity_evaluated": False,
        "selected_canonical_ids": len(selected),
        "retained_outside_scope": plan["retained_outside_scope"],
        "classification_queue": len(plan["classification_queue"]),
        "capture_counts": {key: statuses[key] for key in categories},
        "processing_counts": dict(processed),
        "malformed_unattributed_manifests": malformed,
        "capture_freshness_eligible": statuses["fresh"],
        "full_etl_dry_run_available": False,
        "full_etl_gap": (
            "Local capture extraction can produce held/candidate rows only. It does not execute the complete "
            "identity-resolution, proposal, transactional-write verification, or publication flow."
        ),
        "details_root": str(detail_root),
        "companies": details,
    }
    atomic_json(output_root / "readiness.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    report = audit(args.root)
    print(json.dumps({
        "selected_canonical_ids": report["selected_canonical_ids"],
        "capture_counts": report["capture_counts"],
        "processing_counts": report["processing_counts"],
        "capture_freshness_eligible": report["capture_freshness_eligible"],
        "database_writes": report["database_writes"],
        "paid_provider_calls": report["paid_provider_calls"],
    }, indent=2))


if __name__ == "__main__":
    main()
