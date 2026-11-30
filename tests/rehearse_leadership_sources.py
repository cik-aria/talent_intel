"""Register reviewed leadership captures in disposable PocketBase only."""
import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from relational_fixture import Fixture
from talent_ingest.artifacts import load_snapshot as load_capture, parse_timestamp, validate_url
from talent_ingest.pocketbase import load_snapshot as load_pb_snapshot
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for

REVIEW_ROOT = ROOT / "var" / "leadership_url_review"
REVIEW_PATH = REVIEW_ROOT / "verified_review.json"
REPORT_PATH = ROOT / "var" / "leadership_extraction" / "source_registration.json"
ORG_FIELDS = ("id", "org_id", "name", "full_name", "website", "leadership_url", "leadership_url_verified_at")


def resolve_manifest(row):
    path = Path(row["manifest"])
    if not path.is_absolute():
        path = REVIEW_ROOT / row["group"] / path
    path = path.resolve()
    if not path.is_relative_to(REVIEW_ROOT.resolve()):
        raise ValueError("review manifest escapes leadership review root")
    return path


def validate_review_row(row: dict[str, object], cached_by_id: dict[str, dict[str, object]], *, now: datetime) -> tuple[Path, object]:
    common_required = {
        "company_id",
        "org_id",
        "group",
        "verification_status",
        "url",
        "http_status",
        "final_url",
        "redirects",
        "semantic_verified",
        "verdict",
        "reason",
        "manifest",
        "fetched_at",
        "sha256",
        "evidence",
        "original_value",
    }
    if not common_required.issubset(row):
        raise ValueError("verified review row metadata incomplete")
    if row["group"] not in {"group_a", "group_b"}:
        raise ValueError("verified review row has unsupported group")
    company = cached_by_id.get(str(row["company_id"]))
    if (
        company is None
        or company.get("org_id") != row["org_id"]
        or company.get("leadership_url") != row["original_value"]
    ):
        raise ValueError("review row does not bind to cached organisation source fields")
    original_parts = [part.strip() for part in str(row["original_value"]).split("|")]
    if not original_parts or any(not part for part in original_parts):
        raise ValueError("cached leadership URL field has an empty component")
    for part in original_parts:
        validate_url(part)
    if row["url"] not in original_parts:
        raise ValueError("review endpoint is absent from cached leadership URL field")
    validate_url(str(row["url"]))
    validate_url(str(row["final_url"]))
    if (
        row["verification_status"] != "verified_endpoint"
        or row["semantic_verified"] is not True
        or row["verdict"] not in {"board", "management"}
        or row["http_status"] != 200
        or not isinstance(row["redirects"], list)
        or not isinstance(row["reason"], str)
        or not row["reason"].strip()
    ):
        raise ValueError("verified review row is not registry eligible")

    evidence = row["evidence"]
    if row["group"] == "group_a":
        if row.get("access") != "captured" or not isinstance(evidence, dict):
            raise ValueError("group A capture metadata incomplete")
        if set(evidence) != {"title_headings", "quote", "quote_start", "quote_end"}:
            raise ValueError("group A evidence metadata incomplete")
        headings = evidence["title_headings"]
        if not isinstance(headings, list) or not headings or not all(
            isinstance(value, str) and value.strip() for value in headings
        ):
            raise ValueError("group A decoded title/headings metadata incomplete")
        quotes = [evidence]
    else:
        content_type = row.get("content_type")
        if (
            row.get("metadata_complete") is not True
            or row.get("redirect_metadata_status") != "recorded"
            or not isinstance(content_type, str)
            or content_type.split(";", 1)[0].strip().lower() != "text/html"
            or not isinstance(evidence, list)
            or not evidence
        ):
            raise ValueError("group B capture metadata incomplete")
        kinds = {
            item.get("kind")
            for item in evidence
            if isinstance(item, dict)
        }
        if not {"company", "role_heading"}.issubset(kinds):
            raise ValueError("group B semantic evidence incomplete")
        quotes = evidence

    manifest = resolve_manifest(row)
    bundle = load_capture(manifest, now=now)
    if bundle.get("org_id") != row["org_id"]:
        raise ValueError("capture context org_id mismatch")
    pages = [page for page in bundle["pages"] if page["url"] == row["url"]]
    if len(bundle["pages"]) != 1 or len(pages) != 1:
        raise ValueError("capture request URL binding mismatch")
    page = pages[0]
    if page["sha256"] != row["sha256"]:
        raise ValueError("capture hash mismatch")
    if parse_timestamp(page["fetched_at"]) != parse_timestamp(str(row["fetched_at"])):
        raise ValueError("capture timestamp mismatch")

    content = page["content"]
    for quote in quotes:
        if not isinstance(quote, dict):
            raise ValueError("capture evidence item malformed")
        text = quote.get("quote")
        start = quote.get("quote_start")
        end = quote.get("quote_end")
        if (
            not isinstance(text, str)
            or not text
            or not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or start < 0
            or end <= start
            or content[start:end] != text
        ):
            raise ValueError("capture evidence quote offset mismatch")
    return manifest, bundle

def copy_capture(manifest_path, bundle, destination):
    """Copy verified immutable bytes into the isolated registry root."""
    manifest_path = Path(manifest_path).resolve()
    original_root = manifest_path.parents[2]
    for page in bundle["pages"]:
        relative = Path("blobs") / page["sha256"] / "document.md"
        source = original_root / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if target.read_bytes() != source.read_bytes():
                raise ValueError("fixture capture blob collision")
        else:
            shutil.copyfile(source, target)
        if target.read_bytes() != source.read_bytes():
            raise ValueError("fixture capture blob copy changed bytes")
    target = destination / "runs" / bundle["run_id"] / "manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(manifest_path, target)
    if target.read_bytes() != manifest_path.read_bytes():
        raise ValueError("fixture capture manifest copy changed bytes")
    return str(target)


def main():
    snapshot = load_pb_snapshot(ROOT / "var" / "pb_cache" / "latest.json")
    if len(snapshot["collections"]["organisations"]) != 379:
        raise ValueError("expected fresh 379-organisation cache")
    review_raw = REVIEW_PATH.read_bytes()
    review = json.loads(review_raw.decode("utf-8"))
    expected_counts = {
        "verified_endpoint": 19,
        "blocked_or_transport_failed": 4,
        "captured_pending": 3,
    }
    if (
        review.get("kind") != "leadership_source_review"
        or review.get("snapshot_sha256") != snapshot["sha256"]
        or review.get("counts") != expected_counts
        or review.get("companies") != 13
        or review.get("endpoints") != 26
        or review.get("validated_captures") != 22
        or review.get("production_writes") != 0
        or review.get("paid_calls") != 0
        or not isinstance(review.get("rows"), list)
        or len(review["rows"]) != 26
    ):
        raise ValueError("verified leadership review contract changed")
    verified = [row for row in review["rows"] if row.get("verification_status") == "verified_endpoint"]
    excluded = [row for row in review["rows"] if row.get("verification_status") != "verified_endpoint"]
    if len(verified) != 19 or len(excluded) != 7:
        raise ValueError("verified/excluded endpoint count changed")
    if len({row["url"] for row in verified}) != 19:
        raise ValueError("verified request URLs must be distinct")

    cached_by_id = {row["id"]: row for row in snapshot["collections"]["organisations"]}
    if len(cached_by_id) != 379:
        raise ValueError("cached native organisation IDs are not unique")
    now = datetime.now(timezone.utc)
    checked = [(row, *validate_review_row(row, cached_by_id, now=now)) for row in verified]

    pb = Fixture()
    try:
        _, synthetic = pb.seed([{"name": "full_name", "type": "text"}], [])
        response = pb.client.session.delete(pb.url + path_for("organisations", synthetic[0]["id"]), timeout=10)
        if response.status_code != 204:
            raise RuntimeError("failed to remove synthetic fixture organisation")
        organisations_collection = pb.client.collection("organisations")
        extra_fields = [
            {"name": "full_name", "type": "text"},
            {"name": "leadership_url_verified_at", "type": "date"},
        ]
        pb.client.request(
            "PATCH",
            "/api/collections/" + organisations_collection["id"],
            {"schema": organisations_collection["schema"] + extra_fields},
        )
        for organisation in snapshot["collections"]["organisations"]:
            pb.client.request(
                "POST",
                path_for("organisations"),
                {key: organisation.get(key, "") for key in ORG_FIELDS},
            )
        migrate(pb.client, dry_run=False)
        capture_root = pb.root / "captures"
        registry = SourceRegistry(pb.client, capture_root)
        before = pb.client.records("organisations")
        if len(before) != 379 or {row["id"] for row in before} != set(cached_by_id):
            raise ValueError("fixture did not preserve cached native organisation IDs")

        registered = []
        copied = {}
        for row, manifest, bundle in checked:
            copied_manifest = copy_capture(manifest, bundle, capture_root)
            copied[row["url"]] = copied_manifest
            endpoint = registry.register_endpoint(
                company=row["company_id"],
                url=row["url"],
                purpose=row["verdict"],
                adapter_version="unconfigured",
                allowed_facts=["full_name", "role_title"],
            )
            source = registry.import_capture(endpoint["id"], copied_manifest, now=now)
            binding_checks = {
                "endpoint_company": (endpoint["company"], row["company_id"]),
                "endpoint_url": (endpoint["url"], row["url"]),
                "endpoint_purpose": (endpoint["purpose"], row["verdict"]),
                "adapter_version": (endpoint["adapter_version"], "unconfigured"),
                "endpoint_usability": (endpoint["usability"], "pending_verification"),
                "allowed_facts": (endpoint["allowed_facts"], ["full_name", "role_title"]),
                "source_sha256": (source["content_sha256"], row["sha256"]),
                "source_url": (source["url_raw"], row["url"]),
                "source_fetched_at": (
                    parse_timestamp(source["fetched_at"]),
                    parse_timestamp(row["fetched_at"]).replace(
                        microsecond=(parse_timestamp(row["fetched_at"]).microsecond // 1000) * 1000
                    ),
                ),
            }
            mismatches = {key: values for key, values in binding_checks.items() if values[0] != values[1]}
            if mismatches:
                raise ValueError(f"registered endpoint/source binding changed: {mismatches}")
            registered.append({"org_id": row["org_id"], "company": row["company_id"], "purpose": row["verdict"],
                               "url": row["url"], "endpoint": endpoint["id"], "source": source["id"],
                               "sha256": source["content_sha256"],
                               "capture_fetched_at": row["fetched_at"],
                               "stored_fetched_at": source["fetched_at"]})

        endpoint_ids = {row["endpoint"] for row in registered}
        source_ids = {row["source"] for row in registered}
        if len(endpoint_ids) != 19 or len(source_ids) != 19:
            raise ValueError("registered endpoint/source identities are not distinct")
        if len(pb.client.records("source_registry")) != 19 or len(pb.client.records("sources")) != 19:
            raise ValueError("unexpected first-pass registry counts")

        for row, _, _ in checked:
            endpoint = registry.register_endpoint(
                company=row["company_id"],
                url=row["url"],
                purpose=row["verdict"],
                adapter_version="unconfigured",
                allowed_facts=["full_name", "role_title"],
            )
            source = registry.import_capture(endpoint["id"], copied[row["url"]], now=now)
            expected = next(item for item in registered if item["url"] == row["url"])
            if endpoint["id"] != expected["endpoint"] or source["id"] != expected["source"]:
                raise ValueError("repeat registration/import was not idempotent")
        if len(pb.client.records("source_registry")) != 19 or len(pb.client.records("sources")) != 19:
            raise ValueError("repeat registration/import created duplicates")

        after = pb.client.records("organisations")
        if after != before:
            raise ValueError("source registration mutated organisation records")
        zero_collections = (
            "people", "person_history", "fact_verifications", "record_evidence",
            "identity_resolutions", "entity_apply_audit", "company_discovery_runs",
            "coverage_memberships",
        )
        writes = {name: len(pb.client.records(name)) for name in zero_collections}
        if any(writes.values()):
            raise ValueError("source registration created unsupported evidence or entity writes")

        report = {
            "schema_version": 1,
            "kind": "leadership_source_registration_rehearsal",
            "fixture": "PocketBase 0.22.14 disposable loopback",
            "scope": "eligible source registration only; not certified roster extraction or production",
            "snapshot_sha256": snapshot["sha256"],
            "snapshot_fetched_at": snapshot["fetched_at"],
            "review_sha256": hashlib.sha256(review_raw).hexdigest(),
            "review_counts": expected_counts,
            "verified_included": len(verified),
            "nonverified_excluded": len(excluded),
            "companies_seeded_unchanged": len(after),
            "endpoints_registered": len(endpoint_ids),
            "sources_imported": len(source_ids),
            "repeat_registration_idempotent": True,
            "endpoint_usability": "pending_verification",
            "adapter_version": "unconfigured",
            "allowed_facts": ["full_name", "role_title"],
            "external_network_calls": 0,
            "loopback_fixture": True,
            "paid_provider_calls": 0,
            "production_writes": 0,
            "actual_captured_format": "HTML",
            "storage_metadata_limitation": (
                "SourceRegistry currently records media_type=text/markdown for imported captures; "
                "this metadata is not parser certification and the captured bytes remain HTML."
            ),
            "unsupported_collection_writes": writes,
            "registrations": registered,
            "fixture_root": str(pb.root),
        }
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({
            "verified_included": report["verified_included"],
            "nonverified_excluded": report["nonverified_excluded"],
            "companies_seeded_unchanged": report["companies_seeded_unchanged"],
            "endpoints_registered": report["endpoints_registered"],
            "sources_imported": report["sources_imported"],
            "repeat_registration_idempotent": report["repeat_registration_idempotent"],
            "unsupported_collection_writes": report["unsupported_collection_writes"],
            "production_writes": report["production_writes"],
        }, ensure_ascii=False))
    finally:
        pb.close()


if __name__ == "__main__":
    main()
