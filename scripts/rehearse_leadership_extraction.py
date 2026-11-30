"""Offline rehearsal of reviewed leadership captures through the existing local extractor."""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import load_snapshot
from talent_ingest.local_rosters import extract_local
from talent_ingest.pocketbase import load_snapshot as load_pb_snapshot

EXPECTED_VERIFIED = 19


def _safe_key(company_id, url):
    return hashlib.sha256(f"{company_id}\n{url}".encode()).hexdigest()[:24]


def _validate_review(review):
    rows = review.get("rows")
    if not isinstance(rows, list):
        raise ValueError("review rows must be a list")
    verified = [r for r in rows if r.get("verification_status") == "verified_endpoint" and r.get("semantic_verified") is True]
    if len(verified) != EXPECTED_VERIFIED:
        raise ValueError(f"expected {EXPECTED_VERIFIED} semantic-verified endpoints, found {len(verified)}")
    keys = [(r.get("company_id"), r.get("url")) for r in verified]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate verified endpoint")
    return verified


def _manifest_path(row, review_dir):
    group = row.get("group")
    if group not in {"group_a", "group_b"}:
        raise ValueError("unknown review group")
    group_root = (Path(review_dir).resolve() / group).resolve()
    path = Path(row["manifest"])
    if not path.is_absolute():
        path = group_root / path
    path = path.resolve()
    if not path.is_relative_to(group_root):
        raise ValueError("manifest escapes review group")
    return path


def _evidence_refs(evidence):
    if isinstance(evidence, dict):
        return [evidence]
    if isinstance(evidence, list) and evidence:
        return evidence
    raise ValueError("invalid evidence shape")


def _bind(row, organisation, review_dir):
    required = ("company_id", "org_id", "url", "manifest", "fetched_at", "sha256", "verdict", "evidence")
    if any(not row.get(k) for k in required):
        raise ValueError("review row missing binding metadata")
    if row["company_id"] != organisation.get("id") or row["org_id"] != organisation.get("org_id"):
        raise ValueError("source organisation binding mismatch")
    manifest = _manifest_path(row, review_dir)
    bundle = load_snapshot(manifest)  # default 24-hour freshness contract
    legal_names = {organisation.get("name"), organisation.get("full_name")}
    if bundle.get("org_id") != row["org_id"] or bundle.get("company") not in legal_names:
        raise ValueError("source company mismatch")
    if not organisation.get("website") or bundle.get("website") != organisation["website"]:
        raise ValueError("source website mismatch")
    if len(bundle.get("pages", [])) != 1:
        raise ValueError("endpoint manifest must contain exactly one page")
    page = bundle["pages"][0]
    if page.get("url") != row["url"]:
        raise ValueError("source URL mismatch")
    if page.get("fetched_at") != row["fetched_at"] or page.get("sha256") != row["sha256"]:
        raise ValueError("source clock or hash mismatch")
    for evidence in _evidence_refs(row["evidence"]):
        quote, start, end = evidence.get("quote"), evidence.get("quote_start"), evidence.get("quote_end")
        if not isinstance(quote, str) or not isinstance(start, int) or not isinstance(end, int):
            raise ValueError("invalid evidence offsets")
        if start < 0 or end != start + len(quote) or page["content"][start:end] != quote:
            raise ValueError("evidence quote mismatch")
    return bundle, page, manifest

def process_endpoint(row, organisation, review_dir="."):
    base = {"company_id": row.get("company_id"), "org_id": row.get("org_id"),
            "url": row.get("url"), "section": row.get("verdict"), "manifest": row.get("manifest")}
    try:
        bundle, page, manifest = _bind(row, organisation, review_dir)
        result = extract_local(manifest, row["org_id"])
        raw_count = len(result.get("rows", []))
        is_html = "<html" in page["content"][:2000].lower() or "<!doctype html" in page["content"][:2000].lower()
        if is_html and result.get("adapter") == "markdown-roster-cards-v1":
            return {**base, "status": "held", "reason": "unsupported_html_capture",
                    "candidate_count": 0, "extractor_candidate_count": raw_count,
                    "held_count": 1, "needs_adapter": True,
                    "extractor_status": result.get("status"), "source_sha256": page["sha256"],
                    "source_fetched_at": page["fetched_at"]}
        return {**base, "status": "rehearsed", "reason": result.get("reason"),
                "candidate_count": raw_count, "extractor_candidate_count": raw_count,
                "held_count": 0 if raw_count else 1, "needs_adapter": False,
                "extractor_status": result.get("status"), "source_sha256": page["sha256"],
                "source_fetched_at": page["fetched_at"]}
    except Exception as exc:
        return {**base, "status": "held", "reason": f"binding_or_extraction_error: {exc}",
                "candidate_count": 0, "extractor_candidate_count": 0, "held_count": 1,
                "needs_adapter": False}


def rehearse(review_path, pb_path, output_root):
    review_path, output_root = Path(review_path), Path(output_root)
    review = json.loads(review_path.read_text(encoding="utf-8"))
    pb = load_pb_snapshot(pb_path)
    if review.get("snapshot_sha256") != pb.get("sha256"):
        raise ValueError("review PocketBase snapshot binding mismatch")
    organisations = {r.get("id"): r for r in pb.get("collections", {}).get("organisations", [])}
    rows = _validate_review(review)
    results = []
    endpoint_root = output_root / "endpoints"
    for row in rows:
        org = organisations.get(row.get("company_id"), {})
        item = process_endpoint(row, org, review_path.parent)
        results.append(item)
        path = endpoint_root / _safe_key(str(row.get("company_id")), str(row.get("url"))) / "result.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(item, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    report = {"kind": "leadership_extraction_rehearsal", "recorded_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
              "review": str(review_path.resolve()), "pb_snapshot_sha256": pb["sha256"],
              "selected_endpoints": len(rows), "excluded_endpoints": len(review.get("rows", [])) - len(rows),
              "candidate_count": sum(r["candidate_count"] for r in results),
              "extractor_candidate_count": sum(r["extractor_candidate_count"] for r in results),
              "held_endpoints": sum(r["status"] == "held" for r in results),
              "needs_adapter_endpoints": sum(r["needs_adapter"] for r in results),
              "database_writes": 0, "network_calls": 0, "paid_calls": 0, "results": results}
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", default="var/leadership_url_review/verified_review.json")
    parser.add_argument("--pb", default="var/pb_cache/latest.json")
    parser.add_argument("--output", default="var/leadership_extraction")
    args = parser.parse_args()
    report = rehearse(args.review, args.pb, args.output)
    print(json.dumps({k: report[k] for k in ("selected_endpoints", "excluded_endpoints", "candidate_count", "extractor_candidate_count", "held_endpoints", "needs_adapter_endpoints")}, sort_keys=True))


if __name__ == "__main__":
    main()
