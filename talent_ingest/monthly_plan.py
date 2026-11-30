"""Read-only monthly company scan selection over the canonical update-plan contract.

The caller supplies PocketBase snapshots and explicit due decisions. This module does
not decide fact freshness, discover cohort entries, fetch sources, or write records.
"""

from __future__ import annotations

from .coverage import active, scan_jobs
from .source_registry import fingerprint
from .update_plan import PlanValidationError, plan_update


_DUE_STATES = {"due", "not_due", "held"}
_LIST_STATES = {"complete", "incomplete", "failed"}


def _row_list(rows, label):
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise PlanValidationError(f"{label} must be a list of objects")
    return rows


def _distinct(items):
    return sorted({fingerprint(item): item for item in items}.values(),
                  key=lambda item: (item.get("company", ""), item["reason"]))


def build_monthly_scan_plan(
    organisations,
    coverage_memberships,
    coverage_groups,
    source_registry,
    *,
    due_statuses,
    cohort_lists,
    cycle,
    as_of,
    config_sha256,
):
    """Return one due job per stable PB company ID, with explicit exclusion reasons.

    `due_statuses` contains {company, org_id, cycle, status} records. A status is due,
    not_due, or held; held may carry a reason. A missing, duplicate, or stale
    decision never authorizes work. `cohort_lists` records discovery observations
    ({group_key, status}); a failed or incomplete list cannot imply an exit.
    """
    decisions = _row_list(due_statuses, "due_statuses")
    lists = _row_list(cohort_lists, "cohort_lists")
    orgs = _row_list(organisations, "organisations")
    supplied_members = _row_list(coverage_memberships, "coverage_memberships")
    members = [row for row in supplied_members if isinstance(row.get("company"), str) and row["company"]]
    groups = _row_list(coverage_groups, "coverage_groups")

    # Reuse canonical validation and source/identity holds. This also keeps the
    # final endpoint and exact-URL fetch plan in update_plan's single contract.
    baseline = plan_update(
        orgs, members, groups, source_registry,
        cycle=cycle, as_of=as_of, config_sha256=config_sha256,
    )
    org_by_id = {row["id"]: row for row in orgs}
    selected = {row["group_key"] for row in groups if row["selected"] is True}
    candidates = {
        row["company"]: row["groups"]
        for row in scan_jobs(orgs, members, groups, now=as_of)
    }
    unresolved = []
    for member in supplied_members:
        company = member.get("company")
        if not company:
            unresolved.append({"company": "", "reason": "membership_missing_company_id"})
        elif company not in org_by_id and member.get("group_key") in selected:
            unresolved.append({"company": company, "reason": "membership_unknown_company"})

    by_company = {}
    for row in decisions:
        company = row.get("company")
        if not isinstance(company, str) or not company:
            unresolved.append({"company": "", "reason": "missing_company_id"})
            continue
        if row.get("status") not in _DUE_STATES:
            raise PlanValidationError("due_statuses.status must be due, not_due, or held")
        by_company.setdefault(company, []).append(row)

    for company in sorted(set(by_company) - set(org_by_id)):
        unresolved.append({"company": company, "reason": "unknown_company"})

    held = []
    not_due = []
    due_ids = []
    for company, company_groups in sorted(candidates.items()):
        rows = by_company.get(company, [])
        if not rows:
            unresolved.append({"company": company, "reason": "missing_due_status"})
            continue
        if len(rows) != 1:
            unresolved.append({"company": company, "reason": "conflicting_due_status"})
            continue
        decision = rows[0]
        if decision.get("cycle") != cycle:
            unresolved.append({"company": company, "reason": "stale_due_cycle"})
            continue
        if decision.get("org_id") != org_by_id[company].get("org_id"):
            unresolved.append({"company": company, "reason": "stale_identity"})
            continue
        if org_by_id[company].get("scan_enabled") is not True:
            held.append({"company": company, "reason": "scan_disabled"})
            continue
        if decision["status"] == "not_due":
            not_due.append({"company": company, "groups": company_groups})
        elif decision["status"] == "held":
            held.append({"company": company, "reason": decision.get("reason") or "due_status_held"})
        else:
            due_ids.append(company)

    plan = plan_update(
        orgs, members, groups, source_registry,
        cycle=cycle, as_of=as_of, config_sha256=config_sha256,
        batch_ids=due_ids,
    )
    jobs = []
    for job in plan["jobs"]:
        company = job["company"]
        membership_ids = sorted({
            row["id"] for row in members
            if row.get("company") == company
            and row.get("group_key") in job["groups"]
            and active(row, as_of)
        })
        jobs.append({**job, "membership_ids": membership_ids})
    scheduled = {job["company"] for job in jobs}
    for company in due_ids:
        if company not in scheduled:
            reasons = sorted({item["reason"] for item in baseline["holds"]
                              if item.get("company") == company})
            held.append({"company": company, "reason": reasons[0] if reasons else "update_plan_held"})

    list_by_group = {}
    for row in lists:
        key, status = row.get("group_key"), row.get("status")
        if not isinstance(key, str) or not key or status not in _LIST_STATES:
            raise PlanValidationError("cohort_lists requires group_key and valid status")
        list_by_group.setdefault(key, set()).add(status)
    list_results = [
        {"group_key": key, "status": next(iter(statuses)) if len(statuses) == 1 else "conflicting"}
        for key, statuses in sorted(list_by_group.items())
    ]
    discovery_complete = bool(selected) and all(list_by_group.get(key) == {"complete"} for key in selected)
    held = _distinct(held)
    unresolved = _distinct(unresolved)
    result = {
        **plan,
        "version": "monthly-scan-plan:v1",
        "jobs": jobs,
        "not_due": not_due,
        "held": held,
        "unresolved": unresolved,
        "cohort_lists": list_results,
        "discovery_complete": discovery_complete,
        "scope_status": "configured" if selected else "not_configured",
        "exit_proposals": [],
    }
    result["plan_id"] = fingerprint([
        result["version"], plan["plan_id"], fingerprint(sorted(fingerprint(row) for row in supplied_members)),
        jobs, not_due, held, unresolved, list_results,
    ])
    return result
