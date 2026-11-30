"""Draft payload-shape diagnostics only, not a source-verification boundary.

The historical bridge accepted editable eligibility JSON. Its output is explicitly
non-executable and automated_etl.execute rejects it. Generic source/entity scope
must be certified by a source-specific adapter before a loader can support it.
"""
from collections import Counter

from .artifacts import utc_now, validate_url
from .pocketbase import checksum

BRIDGE_POLICY = 'local-verification-loader-bridge-v1'

# pb_hooks/talent_role_apply.pb.js's own allow-list for a change_title operation: any OTHER
# field that differs in value between before/after is rejected server-side. Mirrored here so a
# row that would be rejected at apply time is instead held now, during plan generation.
CHANGE_TITLE_ALLOWED_FIELDS = {'role_title', 'effective_on', 'evidence_urls', 'last_checked_at'}

# The server (`pb_hooks/talent_role_apply.pb.js`) only accepts these three operation names.
# `local_verification.verify_row` only ever proposes `confirm_existing` or `change_title` (it
# never produces `add_role`/`end_role` - see its docstring), and `confirm_existing` has no
# corresponding server write: the title already matches, so there is nothing to change.
SUPPORTED_OPERATIONS = {'change_title'}
NO_OP_OPERATIONS = {'confirm_existing'}


def _valid_evidence_urls(value):
    if not isinstance(value, list) or not value:
        return False
    for url in value:
        if not isinstance(url, str):
            return False
        try:
            validate_url(url)
        except ValueError:
            return False
    return True


def translate_eligible_row(row, *, pb_url, observed_at):
    """Translate one `local_verification` row result into a loader-shaped outcome.

    Returns a `(kind, payload)` tuple:
      - `('operation', payload)` - payload is byte-for-byte the shape
        `automated_etl.execute()` already consumes (same keys `plan_rows` produces:
        person_id, org_id, expected_revision, expected_roles, operation, before, after,
        evidence_urls, role_decision_ref, idempotency_key).
      - `('unchanged', info)` - the row is verified but there is no write to make
        (`confirm_existing`: the live title already matches). Mirrors `plan_rows`'s own
        `unchanged` bucket for `no_change` proposals.
      - `('held', info)` - the row cannot be safely translated. `info['reason']` is always
        `held_loader_unsupported_shape` with a specific, machine-readable `detail` string;
        never a forced/placeholder payload.

    Never raises: every failure mode is expressed as a `held` result.
    """
    person_id = row.get('candidate_person_id')
    org_id = row.get('org_id')
    op = row.get('proposed_operation')

    if row.get('outcome') != 'eligible_existing_person_role_operation' or not isinstance(op, dict):
        return 'held', {'person_id': person_id, 'org_id': org_id,
                         'reason': 'held_loader_unsupported_shape',
                         'detail': 'row is not an eligible_existing_person_role_operation row '
                                   'with a proposed_operation dict'}

    operation = op.get('operation')
    person_id = op.get('person_id') or person_id

    if operation in NO_OP_OPERATIONS:
        return 'unchanged', {'person_id': person_id, 'org_id': org_id, 'operation': operation}

    if operation not in SUPPORTED_OPERATIONS:
        return 'held', {'person_id': person_id, 'org_id': org_id,
                         'reason': 'held_loader_unsupported_shape',
                         'detail': ('loader v1 (pb_hooks/talent_role_apply.pb.js) only accepts '
                                    'add_role/change_title/end_role; local_verification never '
                                    'produces add_role/end_role, and this row\'s operation '
                                    f'{operation!r} has no corresponding server write')}

    before, after = op.get('before'), op.get('after')
    expected_revision, expected_roles = op.get('expected_revision'), op.get('expected_roles')

    problems = []
    if not isinstance(person_id, str) or not person_id:
        problems.append('missing_person_id')
    if not isinstance(org_id, str) or not org_id:
        problems.append('missing_org_id')
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool):
        problems.append('missing_or_invalid_expected_revision')
    if not isinstance(expected_roles, list) or any(not isinstance(r, dict) for r in expected_roles):
        problems.append('invalid_expected_roles')
    if not isinstance(before, dict):
        problems.append('missing_before_role')
    if not isinstance(after, dict):
        problems.append('missing_after_role')

    if not problems:
        matches = [r for r in expected_roles if r == before]
        if len(matches) != 1:
            problems.append('before_role_not_uniquely_matched_in_expected_roles')
        if after.get('org_id') != org_id:
            problems.append('after_org_id_mismatch')
        role_title = after.get('role_title')
        if not isinstance(role_title, str) or not role_title.strip():
            problems.append('missing_role_title')
        if not _valid_evidence_urls(after.get('evidence_urls')):
            problems.append('invalid_or_missing_evidence_urls')
        for key in set(before) | set(after):
            if key in CHANGE_TITLE_ALLOWED_FIELDS:
                continue
            if before.get(key) != after.get(key):
                problems.append('operation_changes_unrelated_role_field:' + key)

    if problems:
        return 'held', {'person_id': person_id, 'org_id': org_id,
                         'reason': 'held_loader_unsupported_shape',
                         'detail': ';'.join(sorted(set(problems)))}

    after_final = dict(after)
    after_final['last_checked_at'] = observed_at
    evidence_urls = sorted(set(after_final.get('evidence_urls') or []))
    payload = {
        'person_id': person_id, 'org_id': org_id,
        'expected_revision': expected_revision, 'expected_roles': expected_roles,
        'operation': 'change_title', 'before': before, 'after': after_final,
        'evidence_urls': evidence_urls,
        'role_decision_ref': BRIDGE_POLICY + ':' + checksum(
            {'org_id': org_id, 'person_id': person_id, 'before': before, 'after': after_final}),
    }
    # Bound to the exact verified baseline/database/payload, same pattern as automated_etl.plan_rows.
    payload['idempotency_key'] = checksum({'policy': BRIDGE_POLICY, 'database': pb_url, 'payload': payload})
    return 'operation', payload


def build_loader_plan(verification_results, snapshot, *, observed_at=None):
    """Build an `automated_etl`-shaped plan from a `verify_local_candidates.py` results dict.

    `snapshot` must be the exact PocketBase snapshot (`talent_ingest.pocketbase.load_snapshot`
    output) the verification pass itself used - its `sha256` must match
    `verification_results['pb_snapshot_sha256']` exactly, or this raises `ValueError` rather
    than silently planning against a baseline the verification pass never checked (same
    fail-closed pattern as `talent_ingest.decisions.validated_review`).

    Returns `{'policy', 'pb_url', 'observed_at', 'operations', 'held', 'unchanged'}` - the same
    keys `automated_etl.plan_rows` returns, plus executable=False. These draft operations cannot be passed to execute(). No network, no PocketBase
    writes, no LLM calls anywhere in this function.
    """
    if snapshot.get('sha256') != verification_results.get('pb_snapshot_sha256'):
        raise ValueError('snapshot no longer matches the verification pass baseline; '
                          're-run scripts/verify_local_candidates.py against this snapshot first')
    pb_url = snapshot['source_url']
    observed_at = observed_at or utc_now()

    operations, held, unchanged = [], [], []
    for org in verification_results.get('organisations', []):
        if org.get('org_error'):
            held.append({'org_id': org.get('org_id'), 'reason': 'organisation_pipeline_error'})
        for row in org.get('row_results', []):
            if row.get('outcome') != 'eligible_existing_person_role_operation':
                held.append({'org_id': org.get('org_id'), 'person_id': row.get('candidate_person_id'),
                             'reason': row.get('reason') or row.get('outcome') or 'unverified_row'})
                continue
            kind, payload = translate_eligible_row(row, pb_url=pb_url, observed_at=observed_at)
            if kind == 'operation':
                operations.append(payload)
            elif kind == 'unchanged':
                unchanged.append(payload)
            else:
                held.append(payload)

    # Same global safeguard as automated_etl.plan_rows: a person targeted by more than one
    # operation in this plan is held for ALL of them, never just the first - two operations
    # against the same person record share one `expected_revision`, so applying either one
    # first would invalidate the other's baseline at apply time.
    counts = Counter(p['person_id'] for p in operations)
    for p in operations:
        if counts[p['person_id']] > 1:
            held.append({'person_id': p['person_id'], 'org_id': p['org_id'],
                          'reason': 'multiple_operations_for_person'})

    return {
        'policy': BRIDGE_POLICY, 'pb_url': pb_url, 'observed_at': observed_at,
        'executable': False, 'status': 'draft_not_source_certified',
        'operations': [p for p in operations if counts[p['person_id']] == 1],
        'held': held, 'unchanged': unchanged,
    }


def verify_only_summary(plan):
    """Same shape as `automated_etl.run(..., verify_only=True)`'s result - a report that no
    load happened, reporting draft shapes only; execute rejects this policy."""
    return {'status': 'draft_not_source_certified', 'operations': len(plan['operations']), 'held': plan['held']}
