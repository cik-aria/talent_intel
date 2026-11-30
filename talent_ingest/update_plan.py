"""Pure, deterministic proposal planning from supplied canonical PocketBase rows."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from .artifacts import parse_timestamp, validate_url
from .coverage import active
from .source_registry import fingerprint


USABILITY = {"pending_verification", "usable", "needs_repair", "unsuitable"}
MEMBERSHIP_STATUS = {"provisional", "verified", "disputed", "ended"}


class PlanValidationError(ValueError):
    """Supplied canonical rows or planning controls are invalid."""


def _require_collection(value, label):
    if not isinstance(value, list):
        raise PlanValidationError(f"{label} must be a list")
    for row in value:
        if not isinstance(row, dict):
            raise PlanValidationError(f"{label} rows must be objects")
        try:
            fingerprint(row)
        except ValueError as exc:
            raise PlanValidationError(f"{label} contains unsupported JSON value") from exc
    return value


def _required_text(row, field, label):
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise PlanValidationError(f"{label}.{field} must be a non-empty string")
    return value


def _baseline_hash(rows):
    return fingerprint(sorted(fingerprint(row) for row in rows))


def _hold(holds, reason, *, key, company=""):
    value = {"reason": reason, "key": key}
    if company:
        value["company"] = company
    holds[fingerprint(value)] = value


def _unique_by_id(rows, label, holds):
    unique = {}
    conflicts = {}
    for row in rows:
        record_id = _required_text(row, "id", label)
        prior = unique.get(record_id)
        if prior is None:
            unique[record_id] = row
        elif fingerprint(prior) != fingerprint(row):
            conflicts.setdefault(record_id, [prior]).append(row)
    for record_id, variants in conflicts.items():
        _hold(holds, f"conflicting_{label}_id", key=record_id)
        unique.pop(record_id, None)
    return unique, conflicts


def _validate_period(period, label):
    if not isinstance(period, dict):
        raise PlanValidationError(f"{label} period must be an object")
    status = period.get("status")
    if status not in MEMBERSHIP_STATUS:
        raise PlanValidationError(f"{label} has unknown membership status")
    parsed = {}
    for field in ("effective_from", "effective_to"):
        value = period.get(field, "")
        if value not in ("", None):
            if not isinstance(value, str):
                raise PlanValidationError(f"{label}.{field} must be a timestamp string")
            try:
                parsed[field] = parse_timestamp(value)
            except ValueError as exc:
                raise PlanValidationError(f"{label}.{field} is invalid") from exc
    if (
        "effective_from" in parsed
        and "effective_to" in parsed
        and parsed["effective_to"] < parsed["effective_from"]
    ):
        raise PlanValidationError(f"{label} effective_to precedes effective_from")


def _membership_active(row, as_of):
    _validate_period(row, "coverage_membership")
    periods = row.get("periods", [])
    if periods is None:
        periods = []
    if not isinstance(periods, list):
        raise PlanValidationError("coverage_membership.periods must be a list")
    for period in periods:
        _validate_period(period, "coverage_membership")
    try:
        return active(row, as_of)
    except (TypeError, ValueError) as exc:
        raise PlanValidationError("coverage_membership effective period is invalid") from exc


def _validate_controls(cycle, as_of, config_sha256):
    match = re.fullmatch(r"([0-9]{4})-([0-9]{2})", cycle) if isinstance(cycle, str) else None
    if (
        not match
        or int(match.group(1)) == 0
        or not 1 <= int(match.group(2)) <= 12
    ):
        raise PlanValidationError("cycle must be YYYY-MM with a positive year")
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise PlanValidationError("as_of must be a timezone-aware datetime")
    if not isinstance(config_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", config_sha256):
        raise PlanValidationError("config_sha256 must be lowercase SHA-256")
    return as_of.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def plan_update(
    organisations,
    coverage_memberships,
    coverage_groups,
    source_registry,
    *,
    cycle,
    as_of,
    config_sha256,
    batch_ids=None,
):
    """Return a read-only update proposal; perform no fetches or canonical writes."""
    organisations = _require_collection(organisations, "organisation")
    memberships = _require_collection(coverage_memberships, "coverage_membership")
    groups = _require_collection(coverage_groups, "coverage_group")
    sources = _require_collection(source_registry, "source_registry")
    as_of_text = _validate_controls(cycle, as_of, config_sha256)

    holds = {}
    organisations_by_id, org_conflicts = _unique_by_id(
        organisations, "organisation", holds
    )
    memberships_by_id, membership_id_conflicts = _unique_by_id(
        memberships, "membership", holds
    )
    sources_by_id, source_id_conflicts = _unique_by_id(sources, "source", holds)

    for row in groups:
        _required_text(row, "id", "coverage_group")
        _required_text(row, "group_key", "coverage_group")
        if type(row.get("selected")) is not bool:
            raise PlanValidationError("coverage_group.selected must be a boolean")
    groups_by_id, group_id_conflicts = _unique_by_id(groups, "group", holds)
    group_by_key = {}
    conflicting_groups = {
        row["group_key"]
        for variants in group_id_conflicts.values()
        for row in variants
    }
    for row in groups_by_id.values():
        key = row["group_key"]
        if key in conflicting_groups:
            continue
        prior = group_by_key.get(key)
        if prior is None:
            group_by_key[key] = row
        elif fingerprint(prior) != fingerprint(row):
            conflicting_groups.add(key)
            _hold(holds, "conflicting_group_key", key=key)
    for key in conflicting_groups:
        group_by_key.pop(key, None)
    selected_groups = {
        key for key, row in group_by_key.items() if row["selected"] is True
    }

    bad_companies = set()
    for record_id, variants in org_conflicts.items():
        bad_companies.add(record_id)
        for row in variants:
            company = row.get("id")
            if isinstance(company, str):
                bad_companies.add(company)

    external_ids = {}
    for company, row in organisations_by_id.items():
        org_id = row.get("org_id", "")
        if not isinstance(org_id, str):
            raise PlanValidationError("organisation.org_id must be a string when present")
        if org_id:
            external_ids.setdefault(org_id, []).append(company)
        if type(row.get("scan_enabled")) is not bool:
            _hold(holds, "invalid_scan_enabled", key=company, company=company)
            bad_companies.add(company)
    for org_id, companies in external_ids.items():
        if len(companies) > 1:
            _hold(holds, "conflicting_org_id", key=org_id)
            bad_companies.update(companies)

    raw_org_ids = {
        row.get("id") for row in organisations if isinstance(row.get("id"), str)
    }
    if batch_ids is None:
        requested_ids = None
    else:
        if not isinstance(batch_ids, list) or any(
            not isinstance(value, str) or not value for value in batch_ids
        ):
            raise PlanValidationError("batch_ids must be a list of organisation record IDs")
        if len(set(batch_ids)) != len(batch_ids):
            raise PlanValidationError("batch_ids must not contain duplicates")
        unknown = sorted(set(batch_ids) - raw_org_ids)
        if unknown:
            raise PlanValidationError("unknown batch organisation: " + ", ".join(unknown))
        requested_ids = set(batch_ids)

    for variants in membership_id_conflicts.values():
        for row in variants:
            company = row.get("company")
            if isinstance(company, str):
                bad_companies.add(company)
                _hold(
                    holds, "conflicting_membership_id",
                    key=row.get("id", ""), company=company,
                )
    for variants in source_id_conflicts.values():
        for row in variants:
            company = row.get("company")
            if isinstance(company, str):
                bad_companies.add(company)
                _hold(
                    holds, "conflicting_source_id",
                    key=row.get("id", ""), company=company,
                )

    membership_keys = {}
    active_groups = {}
    for membership_id, row in memberships_by_id.items():
        company = _required_text(row, "company", "coverage_membership")
        group = _required_text(row, "group_key", "coverage_membership")
        if row.get("status") not in MEMBERSHIP_STATUS:
            raise PlanValidationError("coverage_membership has unknown status")
        row_is_active = _membership_active(row, as_of)
        if company not in organisations_by_id:
            _hold(
                holds, "membership_unknown_company",
                key=membership_id, company=company,
            )
            continue
        if group not in group_by_key:
            reason = "membership_conflicting_group" if group in conflicting_groups else "membership_unknown_group"
            _hold(holds, reason, key=membership_id, company=company)
            continue
        logical_key = (company, group)
        prior = membership_keys.get(logical_key)
        if prior is not None and fingerprint(prior) != fingerprint(row):
            _hold(
                holds, "conflicting_membership_key",
                key=company + ":" + group, company=company,
            )
            bad_companies.add(company)
            continue
        membership_keys[logical_key] = row
        if group in selected_groups and row_is_active:
            active_groups.setdefault(company, set()).add(group)

    usable_sources = {}
    for source_id, row in sources_by_id.items():
        company = _required_text(row, "company", "source_registry")
        url = _required_text(row, "url", "source_registry")
        _required_text(row, "purpose", "source_registry")
        _required_text(row, "adapter_version", "source_registry")
        usability = row.get("usability")
        if usability not in USABILITY:
            raise PlanValidationError("source_registry has unknown usability")
        try:
            if any(character.isspace() for character in url):
                raise ValueError("URL contains whitespace")
            validate_url(url)
        except ValueError as exc:
            raise PlanValidationError("source_registry URL is invalid") from exc
        if company not in organisations_by_id:
            _hold(holds, "source_unknown_company", key=source_id, company=company)
            continue
        if usability == "usable":
            usable_sources.setdefault(company, []).append(row)

    candidate_ids = set(organisations_by_id)
    if requested_ids is not None:
        candidate_ids &= requested_ids

    jobs = []
    fetch_by_url = {}
    for company in sorted(candidate_ids):
        org = organisations_by_id[company]
        if company in bad_companies or org["scan_enabled"] is not True:
            continue
        company_groups = sorted(active_groups.get(company, ()))
        endpoints = usable_sources.get(company, ())
        if not company_groups:
            continue
        if not endpoints:
            _hold(
                holds, "no_usable_sources", key=company, company=company
            )
            continue
        job_endpoints = []
        for endpoint in sorted(endpoints, key=lambda row: row["id"]):
            url = endpoint["url"]
            fetch_id = fingerprint(["update-fetch:v1", cycle, config_sha256, url])
            context = {"company": company, "endpoint": endpoint["id"]}
            fetch = fetch_by_url.setdefault(
                url, {"id": fetch_id, "url": url, "contexts": []}
            )
            fetch["contexts"].append(context)
            job_endpoints.append({
                "endpoint": endpoint["id"],
                "url": url,
                "purpose": endpoint["purpose"],
                "adapter_version": endpoint["adapter_version"],
                "fetch_id": fetch_id,
            })
        jobs.append({
            "id": fingerprint(["update-job:v1", cycle, company, config_sha256]),
            "company": company,
            "org_id": org.get("org_id", ""),
            "groups": company_groups,
            "endpoints": job_endpoints,
        })

    fetches = []
    for url in sorted(fetch_by_url):
        fetch = fetch_by_url[url]
        fetch["contexts"] = sorted(
            fetch["contexts"], key=lambda value: (value["company"], value["endpoint"])
        )
        fetches.append(fetch)

    baseline_hashes = {
        "organisations": _baseline_hash(organisations),
        "coverage_memberships": _baseline_hash(memberships),
        "coverage_groups": _baseline_hash(groups),
        "source_registry": _baseline_hash(sources),
    }
    baseline_sha256 = fingerprint(baseline_hashes)
    sorted_holds = sorted(
        holds.values(),
        key=lambda value: (
            value["reason"], value.get("company", ""), value["key"]
        ),
    )
    plan_binding = {
        "version": "update-plan:v1",
        "cycle": cycle,
        "as_of": as_of_text,
        "config_sha256": config_sha256,
        "baseline_sha256": baseline_sha256,
        "batch_ids": sorted(requested_ids) if requested_ids is not None else None,
        "job_ids": [job["id"] for job in jobs],
        "fetch_ids": [fetch["id"] for fetch in fetches],
        "holds": sorted_holds,
    }
    return {
        "version": "update-plan:v1",
        "mode": "proposal",
        "authority": "supplied_canonical_pocketbase_rows",
        "network_performed": False,
        "canonical_writes": False,
        "cycle": cycle,
        "as_of": as_of_text,
        "config_sha256": config_sha256,
        "baseline_hashes": baseline_hashes,
        "baseline_sha256": baseline_sha256,
        "plan_id": fingerprint(plan_binding),
        "batch_ids": sorted(requested_ids) if requested_ids is not None else None,
        "jobs": jobs,
        "fetches": fetches,
        "holds": sorted_holds,
    }
