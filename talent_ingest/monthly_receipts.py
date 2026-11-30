"""Fail-closed boundary for projecting canonical monthly scan successes.

The current PB schema has no committed receipt that proves a whole company scan
completed. This function intentionally cannot produce monthly_due inputs yet.
"""

from __future__ import annotations


class ReceiptInputError(ValueError):
    """A caller-supplied PocketBase collection snapshot is malformed."""


class ReceiptContractUnavailable(RuntimeError):
    """The current canonical schema cannot certify monthly scan success."""


def _rows(value, label):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ReceiptInputError(f"{label} must be a list of PocketBase row objects")


def project_prior_successes(organisations, entity_apply_audit, source_registry):
    """Reject projection from the available PB snapshots until a receipt exists.

    These are the relevant current canonical collections. An organisation or
    source `last_success_at` is not proof of a complete company scan, and an
    entity-apply audit only proves its individual transaction. No collection
    currently binds company ID, cycle, frozen plan, completed apply/publish
    stages and commit timestamp as one durable scan-success receipt.
    """
    _rows(organisations, "organisations")
    _rows(entity_apply_audit, "entity_apply_audit")
    _rows(source_registry, "source_registry")
    raise ReceiptContractUnavailable(
        "no committed monthly scan receipt exists in the current PocketBase schema; "
        "cannot project prior_successes from organisation/source timestamps or "
        "individual entity_apply_audit rows"
    )
