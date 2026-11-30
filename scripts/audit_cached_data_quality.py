#!/usr/bin/env python3
"""Read-only data-quality audit of a checksum-verified PocketBase cache snapshot."""
from __future__ import annotations
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from talent_ingest.pocketbase import CACHE_ROOT, load_snapshot

PERSON_FRESHNESS_FIELDS = ("created", "updated", "last_updated", "profiled_date", "validated_date", "risk_scanned_date", "last_manual_edit")
ORG_FRESHNESS_FIELDS = ("created", "updated", "leadership_url_verified_at")
ROLE_REQUIRED_FIELDS = ("role_title", "organization", "status", "source")
RELATIONAL_COLLECTIONS = ("person_history", "risk_records", "source_registry", "sources", "entity_aliases", "identity_resolutions", "coverage_memberships", "record_evidence", "fact_verifications", "migration_batches", "migration_checkpoints", "entity_write_state", "entity_write_plans", "entity_apply_audit", "entity_unique_keys", "coverage_groups", "coverage_seed_receipts", "company_discovery_runs")

def _empty(value):
    return value is None or (isinstance(value, str) and not value.strip())

def _normalise_text(value):
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""

def _exact_identifier(value):
    return value if isinstance(value, str) and value else ""

def _single_url_state(value):
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return "malformed"
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "malformed"
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return "malformed"
    return "valid"

def _url_state(value):
    if _empty(value):
        return "empty"
    if not isinstance(value, str):
        return "malformed"
    if "|" in value:
        parts = [part.strip() for part in value.split("|")]
        if len(parts) >= 2 and all(parts) and all(_single_url_state(part) == "valid" for part in parts):
            return "compound_urls"
        return "malformed"
    return _single_url_state(value)

def _domain(value):
    if _url_state(value) != "valid":
        return ""
    try:
        host = (urlsplit(value).hostname or "").rstrip(".").casefold()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host

def _groups(records, field, normalise=_normalise_text):
    grouped = defaultdict(list)
    for record in records:
        raw = record.get(field)
        key = normalise(raw)
        if key:
            grouped[key].append({"record_id": record.get("id", ""), "raw_value": raw})
    result = []
    for key, members in sorted(grouped.items()):
        if len(members) > 1:
            result.append({
                "normalised_value": key,
                "raw_value": members[0]["raw_value"],
                "raw_values": [m["raw_value"] for m in members],
                "record_ids": [m["record_id"] for m in members],
            })
    return result

def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text += "T00:00:00+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)

def _freshness(records, fields):
    output = {}
    for field in fields:
        valid = []
        missing = malformed = 0
        for record in records:
            raw = record.get(field)
            if _empty(raw):
                missing += 1
            else:
                parsed = _parse_time(raw)
                if parsed is None:
                    malformed += 1
                else:
                    valid.append((parsed, raw))
        valid.sort(key=lambda item: item[0])
        output[field] = {
            "present": len(valid) + malformed,
            "missing": missing,
            "malformed": malformed,
            "oldest": valid[0][1] if valid else "",
            "latest": valid[-1][1] if valid else "",
        }
    return output

def _url_issues(records, fields):
    summary, details = {}, {}
    for field in fields:
        buckets = {"empty": [], "malformed": [], "compound_urls": []}
        for record in records:
            raw = record.get(field)
            state = _url_state(raw)
            if state in buckets:
                issue = {"record_id": record.get("id", ""), "raw_value": raw}
                if state == "compound_urls":
                    issue["parts"] = [part.strip() for part in raw.split("|")]
                buckets[state].append(issue)
        summary[field] = {kind: len(rows) for kind, rows in buckets.items()}
        details[field] = buckets
    return summary, details

def _role_audit(people):
    missing_fields = {field: 0 for field in ROLE_REQUIRED_FIELDS}
    source_evidence = {"empty": 0, "single_url": 0, "non_url_text": 0, "compound_or_annotated": 0}
    confidence = {"missing": 0, "malformed": 0, "out_of_range": 0}
    total = people_without_roles = malformed_container = invalid_is_current = 0
    date_precision_conflicts = 0
    details = []
    for person in people:
        roles = person.get("roles")
        if roles is None or roles == []:
            people_without_roles += 1
            continue
        if not isinstance(roles, list):
            malformed_container += 1
            details.append({"person_id": person.get("id", ""), "role_index": None, "issues": ["malformed_roles_container"], "raw_roles": roles})
            continue
        for index, role in enumerate(roles):
            total += 1
            if not isinstance(role, dict):
                details.append({"person_id": person.get("id", ""), "role_index": index, "issues": ["malformed_role"], "raw_role": role})
                continue
            issues = []
            for field in ROLE_REQUIRED_FIELDS:
                if _empty(role.get(field)):
                    missing_fields[field] += 1
                    issues.append("missing_" + field)
            raw_source = role.get("source")
            state = _url_state(raw_source)
            if state == "empty":
                source_evidence["empty"] += 1
                issues.append("missing_source")
            elif state == "valid":
                source_evidence["single_url"] += 1
            elif isinstance(raw_source, str) and ("http://" in raw_source or "https://" in raw_source):
                source_evidence["compound_or_annotated"] += 1
                issues.append("compound_or_annotated_source")
            else:
                source_evidence["non_url_text"] += 1
                issues.append("non_url_source_citation")
            if not isinstance(role.get("is_current"), bool):
                invalid_is_current += 1
                issues.append("invalid_is_current")
            raw_confidence = role.get("source_confidence")
            if _empty(raw_confidence):
                confidence["missing"] += 1
                issues.append("missing_source_confidence")
            elif type(raw_confidence) not in (int, float):
                confidence["malformed"] += 1
                issues.append("malformed_source_confidence")
            elif not 0 <= raw_confidence <= 1:
                confidence["out_of_range"] += 1
                issues.append("out_of_range_source_confidence")
            for value_field, precision_field in (("year_from", "year_from_precision"), ("year_to", "year_to_precision")):
                precision = role.get(precision_field)
                if _empty(role.get(value_field)) and isinstance(precision, str) and precision.casefold() not in {"", "unknown", "n_a", "na"}:
                    date_precision_conflicts += 1
                    issues.append("missing_" + value_field + "_with_" + precision_field)
            if issues:
                details.append({"person_id": person.get("id", ""), "person_name_raw": person.get("full_name"), "role_index": index, "issues": issues, "raw_role": role})
    return {
        "total": total,
        "people_without_roles": people_without_roles,
        "malformed_container": malformed_container,
        "missing_fields": missing_fields,
        "invalid_is_current": invalid_is_current,
        "source_evidence": source_evidence,
        "source_confidence": confidence,
        "date_precision_conflicts": date_precision_conflicts,
    }, details

def audit_snapshot(snapshot, max_age_hours=24, audited_at=None):
    audited_at = audited_at or datetime.now(timezone.utc)
    if audited_at.tzinfo is None:
        raise ValueError("audited_at must be timezone-aware")
    snapshot_time = _parse_time(snapshot.get("fetched_at"))
    age_hours = (audited_at.astimezone(timezone.utc) - snapshot_time).total_seconds() / 3600 if snapshot_time else None
    collections = snapshot.get("collections")
    if not isinstance(collections, dict):
        raise ValueError("snapshot collections missing")
    people = collections.get("people")
    organisations = collections.get("organisations")
    deletions = collections.get("deletions")
    if not all(isinstance(value, list) for value in (people, organisations, deletions)):
        raise ValueError("legacy PocketBase snapshot collections incomplete")
    if any(not isinstance(row, dict) for row in people + organisations + deletions):
        raise ValueError("snapshot records must be objects")

    duplicate_org_ids = _groups(organisations, "org_id", _exact_identifier)
    duplicate_person_ids = {"source_linkedin": _groups(people, "source_linkedin", _exact_identifier), "photo_qid": _groups(people, "photo_qid", _exact_identifier)}
    person_names = _groups(people, "full_name")
    organisation_names = _groups(organisations, "name")
    organisation_domains = _groups(organisations, "website", _domain)
    org_url_summary, org_url_details = _url_issues(organisations, ("website", "leadership_url"))
    role_summary, role_details = _role_audit(people)

    if any("registration_number" in row for row in organisations):
        registration_groups = _groups(organisations, "registration_number")
        registration_availability = {"status": "available", "duplicate_value_groups": len(registration_groups)}
    else:
        registration_groups = []
        registration_availability = {"status": "not_available", "reason": "registration_number is absent from the cached organisation schema"}

    def relation_status(name):
        return {"status": "available"} if name in collections else {"status": "not_available", "reason": name + " is not present in this legacy cached snapshot"}

    availability = {
        "registration_conflicts": registration_availability,
        "relational_sources": relation_status("sources"),
        "record_evidence": relation_status("record_evidence"),
        "fact_verifications": relation_status("fact_verifications"),
        "person_history": {
            "status": "available" if "person_history" in collections else "legacy_embedded_observations",
            "reason": "" if "person_history" in collections else "roles are embedded in people records; person_history is absent",
        },
        "other_relational_collections": {name: relation_status(name) for name in RELATIONAL_COLLECTIONS if name not in {"sources", "record_evidence", "fact_verifications", "person_history"}},
    }
    return {
        "schema_version": 1,
        "audit_kind": "offline_cached_data_quality",
        "audit": {
            "generated_at": audited_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "accepted_max_age_hours": max_age_hours,
            "snapshot_age_hours": round(age_hours, 3) if age_hours is not None else None,
            "within_accepted_age": age_hours is not None and -5 / 60 <= age_hours <= max_age_hours,
            "current_within_24h": age_hours is not None and -5 / 60 <= age_hours <= 24,
            "basis_mode": "historical" if max_age_hours > 24 else "current",
        },
        "snapshot": {
            "sha256": snapshot.get("sha256", ""),
            "fetched_at": snapshot.get("fetched_at", ""),
            "source_url": snapshot.get("source_url", ""),
            "counts": {"people": len(people), "organisations": len(organisations), "deletions": len(deletions)},
        },
        "classification": {
            "identity_candidates": "candidate_only",
            "note": "Name and website-domain matches are review candidates, not confirmed duplicate identities.",
        },
        "availability": availability,
        "summary": {
            "external_org_id_collision_candidate_groups": len(duplicate_org_ids),
            "external_person_id_collision_candidate_groups": {field: len(groups) for field, groups in duplicate_person_ids.items()},
            "person_name_candidate_groups": len(person_names),
            "organisation_name_candidate_groups": len(organisation_names),
            "organisation_domain_candidate_groups": len(organisation_domains),
            "registration_value_groups": len(registration_groups) if registration_availability["status"] == "available" else None,
            "organisation_urls": org_url_summary,
            "roles": role_summary,
        },
        "freshness": {
            "snapshot_fetched_at": snapshot.get("fetched_at", ""),
            "people": _freshness(people, PERSON_FRESHNESS_FIELDS),
            "organisations": _freshness(organisations, ORG_FRESHNESS_FIELDS),
        },
        "details": {
            "duplicate_external_org_ids": duplicate_org_ids,
            "duplicate_external_person_ids": duplicate_person_ids,
            "person_name_candidates": person_names,
            "organisation_name_candidates": organisation_names,
            "organisation_domain_candidates": organisation_domains,
            "registration_value_groups": registration_groups,
            "organisation_url_issues": org_url_details,
            "role_observations": role_details,
        },
        "limitations": [
            "Offline audit only; URL reachability was not tested.",
            "Name and domain matches do not establish person or organisation identity.",
            "Embedded roles are legacy observations, not a complete relational history.",
            "Absent relational collections are reported as not_available, not as zero issues.",
        ],
    }

def _markdown(report):
    lines = [
        "# Offline data-quality detail", "",
        "- Snapshot SHA-256: " + report["snapshot"]["sha256"],
        "- Snapshot fetched: " + report["snapshot"]["fetched_at"], "",
        "This file contains raw values and record IDs for local review. Candidate groups are not confirmed identities.", "",
    ]
    sections = (
        ("External organisation identifier collision candidates", report["details"]["duplicate_external_org_ids"]),
        ("External person identifier collision candidates: source_linkedin", report["details"]["duplicate_external_person_ids"]["source_linkedin"]),
        ("External person identifier collision candidates: photo_qid", report["details"]["duplicate_external_person_ids"]["photo_qid"]),
        ("Person-name candidates", report["details"]["person_name_candidates"]),
        ("Organisation-name candidates", report["details"]["organisation_name_candidates"]),
        ("Organisation-domain candidates", report["details"]["organisation_domain_candidates"]),
        ("Registration value groups", report["details"]["registration_value_groups"]),
        ("Role observations", report["details"]["role_observations"]),
    )
    for title, rows in sections:
        lines.extend(["## " + title, ""])
        if rows:
            lines.extend("- " + json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows)
        else:
            lines.append("- None observed in available fields.")
        lines.append("")
    lines.extend(["## Organisation URL observations", ""])
    for field, states in report["details"]["organisation_url_issues"].items():
        for state, rows in states.items():
            for row in rows:
                lines.append("- " + field + " / " + state + ": " + json.dumps(row, ensure_ascii=False, sort_keys=True))
    lines.append("")
    return "\n".join(lines)

def write_report(snapshot, output_root, max_age_hours=24):
    report = audit_snapshot(snapshot, max_age_hours=max_age_hours)
    digest = report["snapshot"]["sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("snapshot SHA-256 missing or malformed")
    destination = Path(output_root) / digest[:16].lower()
    destination.mkdir(parents=True, exist_ok=True)
    json_path = destination / "audit.json"
    markdown_path = destination / "details.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown_path.write_text(_markdown(report), encoding="utf-8")
    return json_path, markdown_path

def main(argv=None):
    parser = argparse.ArgumentParser(description="Audit a checksum-verified cached PocketBase snapshot without network access.")
    parser.add_argument("--snapshot", type=Path, default=CACHE_ROOT / "latest.json", help="Snapshot JSON or checksum-bearing latest.json pointer.")
    parser.add_argument("--output", type=Path, default=ROOT / "var" / "data_quality_audit", help="Private output directory.")
    parser.add_argument("--max-age-hours", type=float, default=24, help="Maximum accepted snapshot age passed to verified cache loader.")
    args = parser.parse_args(argv)
    snapshot = load_snapshot(args.snapshot, max_age_hours=args.max_age_hours)
    json_path, markdown_path = write_report(snapshot, args.output, max_age_hours=args.max_age_hours)
    report = audit_snapshot(snapshot, max_age_hours=args.max_age_hours)
    print(json.dumps({"snapshot": report["snapshot"], "summary": report["summary"], "availability": report["availability"], "outputs": [str(json_path), str(markdown_path)]}, ensure_ascii=False, indent=2, sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
