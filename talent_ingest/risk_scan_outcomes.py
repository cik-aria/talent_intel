"""Pure diagnostic outcomes for bounded risk scans; never creates risk records."""
from copy import deepcopy
import re

from .source_registry import fingerprint

STATUSES = {"completed", "failed", "partial", "unsupported"}


def _subject(value):
    return (isinstance(value, dict) and len(value) == 1
            and set(value) <= {"person", "company"}
            and isinstance(next(iter(value.values())), str)
            and re.fullmatch(r"[a-z0-9]{15}", next(iter(value.values()))) is not None)


def _evidence(ref):
    return (isinstance(ref, dict) and set(ref) == {"source", "quote", "quote_start", "quote_end"}
            and isinstance(ref["source"], str) and re.fullmatch(r"[a-z0-9]{15}", ref["source"])
            and isinstance(ref["quote"], str) and bool(ref["quote"].strip())
            and type(ref["quote_start"]) is int and type(ref["quote_end"]) is int
            and ref["quote_start"] >= 0
            and ref["quote_end"] - ref["quote_start"] == len(ref["quote"]))


def report_scan_outcome(scan, *, expected_subject, existing, certify=None):
    """Return an immutable, diagnostic-only scan outcome.

    Completed outcomes additionally require a trusted injected certifier. That callback owns
    capture replay, exact subject binding and complete configured-scope verification. A
    no-findings outcome never creates or updates risk_records.
    """
    required = {"scan_key", "retry_of", "subject", "status", "certified", "findings", "evidence", "detail"}
    if not isinstance(scan, dict) or set(scan) != required:
        raise ValueError("exact risk scan outcome shape required")
    if not _subject(expected_subject) or scan["subject"] != expected_subject:
        raise ValueError("risk scan subject mismatch")
    if not isinstance(scan["scan_key"], str) or not re.fullmatch(r"[a-f0-9]{32}", scan["scan_key"]):
        raise ValueError("invalid scan key")
    if not isinstance(scan["retry_of"], str) or (scan["retry_of"] and not re.fullmatch(r"[a-f0-9]{15}", scan["retry_of"])):
        raise ValueError("invalid retry reference")
    if scan["status"] not in STATUSES or type(scan["certified"]) is not bool:
        raise ValueError("invalid scan status")
    if (not isinstance(scan["findings"], list)
            or any(not isinstance(value, str) or not value.strip() for value in scan["findings"])):
        raise ValueError("invalid diagnostic findings")
    if not isinstance(scan["evidence"], list) or any(not _evidence(ref) for ref in scan["evidence"]):
        raise ValueError("invalid scan evidence")
    if not isinstance(scan["detail"], str) or not scan["detail"].strip():
        raise ValueError("scan detail required")
    if scan["status"] == "completed":
        if not scan["certified"] or not scan["evidence"]:
            raise ValueError("completed scan requires certified source evidence")
        if not callable(certify):
            raise ValueError("trusted scan certification required")
        try:
            certified = certify(deepcopy(scan), deepcopy(expected_subject))
        except Exception as exc:
            raise ValueError("trusted scan certification failed") from exc
        if certified is not True:
            raise ValueError("trusted scan certification failed")
        classification = "certified_no_findings" if not scan["findings"] else "findings_require_risk_planner"
    else:
        if scan["certified"]:
            raise ValueError("incomplete scan cannot be certified")
        classification = scan["status"]

    if not isinstance(existing, list) or any(not isinstance(row, dict) for row in existing):
        raise ValueError("existing outcomes must be a list")
    by_id = {}
    for row in existing:
        row_id = row.get("id")
        if not isinstance(row_id, str) or not re.fullmatch(r"[a-f0-9]{15}", row_id) or row_id in by_id:
            raise ValueError("invalid existing outcome set")
        by_id[row_id] = row
    if scan["retry_of"]:
        prior = by_id.get(scan["retry_of"])
        if prior is None or prior.get("subject") != expected_subject:
            raise ValueError("retry outcome missing or wrong subject")
        if prior.get("status") == "completed":
            raise ValueError("completed scan cannot be retried")

    outcome_id = fingerprint(["risk-scan-outcome:v1", scan["scan_key"], scan["subject"]])[:15]
    result = {
        "schema_version": 1,
        "id": outcome_id,
        "scan_key": scan["scan_key"],
        "retry_of": scan["retry_of"],
        "subject": deepcopy(scan["subject"]),
        "status": scan["status"],
        "classification": classification,
        "certified": scan["certified"],
        "findings": deepcopy(scan["findings"]),
        "evidence": deepcopy(scan["evidence"]),
        "detail": scan["detail"],
        "canonical_risk_records_created": 0,
    }
    prior = by_id.get(outcome_id)
    if prior is not None:
        if prior != result:
            raise ValueError("scan key payload conflict")
        return deepcopy(prior)
    return result
