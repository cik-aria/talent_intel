"""Pure 30-day operational scan-due decisions from caller-supplied PB rows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from .artifacts import parse_timestamp


FRESHNESS_DAYS = 30
_EXCEPTION_STATES = {"failed", "held"}


class DueValidationError(ValueError):
    """The supplied canonical snapshot cannot produce safe due decisions."""


def _rows(value, label):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise DueValidationError(f"{label} must be a list of objects")
    return value


def _company_reference(row, companies, label):
    company = row.get("company")
    if not isinstance(company, str) or company not in companies:
        raise DueValidationError(f"{label} has unknown or missing PB company ID")
    if row.get("org_id") != companies[company]:
        raise DueValidationError(f"{label} has stale company identity")
    return company


def derive_monthly_due_statuses(
    organisations,
    prior_successes,
    scan_exceptions,
    *,
    cycle,
    as_of,
):
    """Return sorted decisions compatible with monthly_plan's due_statuses input.

    `prior_successes` contains at most one trusted last-success row per PB company:
    {company, org_id, succeeded_at}. A missing row means never successfully
    scanned. `scan_exceptions` contains at most one current-cycle row per company:
    {company, org_id, cycle, status, event_at}, where status is failed or held.
    An unresolved failure requires retry; a later trusted success resolves it.
    A hold blocks work until explicitly removed from the supplied snapshot.
    Neither a failed attempt nor an absent cohort-list entry creates an exit.
    """
    if not isinstance(cycle, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", cycle):
        raise DueValidationError("cycle must be YYYY-MM")
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise DueValidationError("as_of must be timezone-aware")
    if as_of.strftime("%Y-%m") != cycle:
        raise DueValidationError("cycle does not match as_of month")
    now = as_of.astimezone(timezone.utc)

    companies = {}
    external_ids = set()
    for row in _rows(organisations, "organisations"):
        company = row.get("id")
        org_id = row.get("org_id", "")
        if not isinstance(company, str) or not company or not isinstance(org_id, str):
            raise DueValidationError("organisation requires PB id and string org_id")
        if company in companies or (org_id and org_id in external_ids):
            raise DueValidationError("duplicate company identity")
        companies[company] = org_id
        if org_id:
            external_ids.add(org_id)

    successes = {}
    for row in _rows(prior_successes, "prior_successes"):
        company = _company_reference(row, companies, "prior_successes")
        if company in successes:
            raise DueValidationError("duplicate prior success for company")
        try:
            succeeded_at = parse_timestamp(row.get("succeeded_at"))
        except ValueError as exc:
            raise DueValidationError("invalid last successful scan timestamp") from exc
        if succeeded_at > now:
            raise DueValidationError("successful scan timestamp is in the future")
        successes[company] = succeeded_at

    exceptions = {}
    for row in _rows(scan_exceptions, "scan_exceptions"):
        company = _company_reference(row, companies, "scan_exceptions")
        if company in exceptions:
            raise DueValidationError("duplicate scan exception for company")
        if row.get("cycle") != cycle:
            raise DueValidationError("scan exception belongs to another cycle")
        if not isinstance(row.get("status"), str) or row["status"] not in _EXCEPTION_STATES:
            raise DueValidationError("scan exception status must be failed or held")
        if row["status"] == "held" and (
            not isinstance(row.get("reason"), str) or not row["reason"].strip()
        ):
            raise DueValidationError("held scan exception requires a reason")
        try:
            event_at = parse_timestamp(row.get("event_at"))
        except ValueError as exc:
            raise DueValidationError("invalid scan exception event timestamp") from exc
        if event_at > now or event_at.astimezone(as_of.tzinfo).strftime("%Y-%m") != cycle:
            raise DueValidationError("scan exception event is outside current cycle or in the future")
        exceptions[company] = (row, event_at)

    decisions = []
    for company, org_id in sorted(companies.items()):
        decision = {"company": company, "org_id": org_id, "cycle": cycle}
        exception = exceptions.get(company)
        last_success = successes.get(company)
        if exception and exception[0]["status"] == "held":
            decision.update(status="held", reason=exception[0]["reason"])
        elif exception and exception[0]["status"] == "failed" and (
            last_success is None or last_success <= exception[1]
        ):
            decision["status"] = "due"
        else:
            decision["status"] = (
                "due" if last_success is None or now - last_success >= timedelta(days=FRESHNESS_DAYS)
                else "not_due"
            )
        decisions.append(decision)
    return decisions
