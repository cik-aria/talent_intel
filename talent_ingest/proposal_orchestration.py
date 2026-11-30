"""Certifies and stages person_updates/history_updates proposals for entity_apply's writer.

A proposal from plan_person()/plan_history() is never passed directly to stage_operation or a
writer: this module is the translation-and-certification step between "here is an uncertified
proposal" and "here is a sealed plan ready to dispatch". It re-derives per-field proofs in the
exact shape stage_operation requires, persists any identity decision a creation proposal needs
(idempotently, re-verified against live PocketBase - never trusted blindly), and gives every
staged operation a stable, deterministic operation_key instead of a fresh random one, so
re-orchestrating the identical proposal (e.g. after a lost dispatch response) reuses the same
key and lands on entity_apply's own already_applied idempotency path rather than risking a
second write.

Both plan_person() and plan_history() always return certification='pending' and (for person)
stage_ready=False on every outcome, including 'proposed' - those fields are never flipped by
either planner. They are a contract marker for the orchestrator (namely, this module) that
further gates are required before dispatch, not a machine-checked boolean this module can test
for truthiness. The real, checkable gate is outcome == 'proposed' plus the operation/proofs
shape below.
"""
import json

from .entity_apply import stage_operation
from .source_registry import fingerprint


class OrchestrationError(ValueError):
    """A proposal cannot be staged as-is."""


def operation_key(operation):
    """Deterministic 32-hex operation_key derived from the operation's own content (version,
    operation name, target, expected_revision, fields) - not a fresh uuid4() per call.

    Two independently produced proposals that resolve to the byte-identical operation (same
    target at the same expected_revision with the same field values) are, by construction, the
    same request for idempotency purposes: entity_apply.py's own dispatch/audit contract already
    keys on operation_key, so giving identical operations identical keys means retrying an
    orchestration - deliberately or after a lost response - reuses the original key and hits
    already_applied instead of minting a new plan. A genuinely different operation (a changed
    field, or a bumped expected_revision because the target moved) naturally gets a different
    key, exactly as a fresh attempt should.
    """
    return fingerprint(operation)[:32]


def dispatch_payload(plan):
    """Shape a stage_operation() result into the {'plan_id','payload_hash','operation_key'}
    dispatch payload EntityApplyClient.dispatch() / POST /api/talent/v2/apply expects."""
    return {'plan_id': plan['id'], 'payload_hash': plan['payload_hash'],
            'operation_key': json.loads(plan['payload_json'])['operation_key']}


def _require_proposed(proposal):
    if not isinstance(proposal, dict) or proposal.get('outcome') != 'proposed':
        raise OrchestrationError("only a proposal with outcome=='proposed' can be staged; got " +
                                  repr(proposal.get('outcome') if isinstance(proposal, dict) else proposal))
    operation = proposal.get('operation')
    if not isinstance(operation, dict) or 'fields' not in operation:
        raise OrchestrationError('proposal has no stageable operation')
    return operation


def stage_person_proposal(registry, resolver, proposal, *, actor, now, certifiers):
    """Certify and stage a talent_ingest.person_updates.plan_person() proposal.

    For a new-person proposal (identity_persistence_required=True), first durably persists the
    proposal's own identity_decision via EntityResolver.persist() - idempotent (a retry reuses
    the same identity_resolutions row) and self-verifying: persist() re-resolves against live
    PocketBase and refuses a decision that is stale or no longer matches what a fresh resolve()
    would produce, so this never trusts the proposal's captured decision blindly.
    """
    operation = _require_proposed(proposal)
    proofs = proposal.get('proofs')
    if not isinstance(proofs, dict) or set(proofs) != set(operation['fields']):
        raise OrchestrationError('proposal proofs do not exactly cover every operation field')
    identity = None
    if proposal.get('identity_persistence_required'):
        decision = proposal.get('identity_decision')
        if not isinstance(decision, dict):
            raise OrchestrationError('identity_persistence_required but no identity_decision present')
        saved = resolver.persist(decision, now=now)
        identity = saved['id']
    return stage_operation(registry, operation, proofs, actor=actor,
                            operation_key=operation_key(operation), now=now,
                            certifiers=certifiers, identity=identity)


def _stage_single_evidence_proposal(kind, registry, proposal, *, actor, now, certifiers):
    """Shared by stage_history_proposal and stage_risk_proposal: both plan_history() and
    plan_risk() carry one flat evidence list (not person_updates' per-field proof map) - every
    field the proposed operation touches is treated as backed by the SAME evidence reference,
    because neither planner records which reference supports which field. Exactly one evidence
    reference is required - more than one is ambiguous (ambiguous field-to-source binding is a
    real gap this module refuses to guess at, not an oversight) and is rejected rather than
    silently applied to every field.
    """
    operation = _require_proposed(proposal)
    evidence = proposal.get('evidence')
    if not isinstance(evidence, list) or len(evidence) != 1:
        raise OrchestrationError(f'{kind} proposal must carry exactly one evidence reference to stage; '
                                  'got ' + str(len(evidence) if isinstance(evidence, list) else evidence))
    proof = evidence[0]
    proofs = {field: proof for field in operation['fields']}
    return stage_operation(registry, operation, proofs, actor=actor,
                            operation_key=operation_key(operation), now=now,
                            certifiers=certifiers)


def stage_history_proposal(registry, proposal, *, actor, now, certifiers):
    """Certify and stage a talent_ingest.history_updates.plan_history() proposal. See
    _stage_single_evidence_proposal for the shared single-evidence-reference contract."""
    return _stage_single_evidence_proposal('history', registry, proposal, actor=actor, now=now, certifiers=certifiers)


def stage_risk_proposal(registry, proposal, *, actor, now, certifiers):
    """Certify and stage a talent_ingest.risk_records.plan_risk() proposal. See
    _stage_single_evidence_proposal for the shared single-evidence-reference contract."""
    return _stage_single_evidence_proposal('risk', registry, proposal, actor=actor, now=now, certifiers=certifiers)
