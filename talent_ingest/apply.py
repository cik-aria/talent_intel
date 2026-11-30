"""Apply reviewed role decisions through the transactional PocketBase route.

The server checks the expected baseline and claims the idempotency key in
one transaction. This client does not patch the people collection directly."""
import hashlib
import json
import os
from pathlib import Path
from .artifacts import validate_url
from .role_decisions import (TERMINAL_ACTIONS, bind_to_review, confirmed_role_targets,
                             load_decision, operation_identity, validate_row)

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ReviewerClient:
    """Authenticates as a named reviewer's `users` record, never the shared superuser.

    The apply-role-decision route rejects superuser/admin tokens by design (verified: an
    authRecord is only populated for auth-collection records) so that every apply is
    attributable to one accountable human reviewer.
    """
    def __init__(self, url, token):
        validate_url(url)
        self.url = url.rstrip('/')
        self.token = token

    @classmethod
    def from_env(cls):
        from dotenv import load_dotenv
        load_dotenv(ROOT / '.env', override=False)
        url = os.getenv('POCKETBASE_URL', '')
        email = os.getenv('PB_ETL_EMAIL') or os.getenv('PB_REVIEWER_EMAIL', '')
        password = os.getenv('PB_ETL_PASSWORD') or os.getenv('PB_REVIEWER_PASSWORD', '')
        if not url:
            raise ValueError('POCKETBASE_URL is required')
        if not email or not password:
            raise ValueError('PB_REVIEWER_EMAIL and PB_REVIEWER_PASSWORD are required; '
                              'apply must run as a named reviewer, never the shared superuser')
        import requests
        response = requests.post(url.rstrip('/') + '/api/collections/users/auth-with-password',
                                  json={'identity': email, 'password': password}, timeout=20)
        if response.status_code != 200:
            raise RuntimeError('reviewer authentication failed: HTTP ' + str(response.status_code))
        return cls(url, response.json()['token'])

    def _headers(self):
        return {'Authorization': 'Bearer ' + self.token}

    def get_person(self, person_id):
        import requests
        response = requests.get(self.url + '/api/collections/people/records/' + person_id,
                                 headers=self._headers(), timeout=20)
        if response.status_code != 200:
            raise RuntimeError('failed to read person ' + person_id + ': HTTP ' + str(response.status_code))
        return response.json()

    def apply_role_decision(self, payload):
        import requests
        response = requests.post(self.url + '/api/talent/apply-role-decision',
                                  headers=self._headers(), json=payload, timeout=30)
        return response.status_code, response.json()


def role_matches(candidate, needle):
    return json.dumps(candidate, sort_keys=True, ensure_ascii=False) == json.dumps(needle, sort_keys=True, ensure_ascii=False)


def build_patch(existing_roles, row):
    """Return a NEW roles list with exactly the reviewed entry added/replaced. Every other
    entry is preserved unchanged (same object content, same relative order)."""
    if row['action'] == 'add_role':
        return existing_roles + [row['after']]
    if row['action'] not in ('change_title', 'end_role'):
        raise ValueError('row is not an applyable action: ' + row['action'])
    before = row['before']
    matches = [i for i, existing in enumerate(existing_roles) if role_matches(existing, before)]
    if len(matches) != 1:
        raise ValueError('the reviewed role no longer matches the live record exactly '
                          '(found ' + str(len(matches)) + ' matches); re-review before applying')
    index = matches[0]
    return existing_roles[:index] + [row['after']] + existing_roles[index + 1:]


def idempotency_key(role_decision_sha256, operation_id):
    return digest((role_decision_sha256 + ':' + operation_id).encode('utf-8'))


def verify_row_against_review(role_decision, row):
    """Re-derive every approved fact from the immutable review and identity decision.

    `role_decision.json` is a file a human can hand-edit, so apply trusts none of its claims about
    itself. This rebuilds the approved operation from the hash-verified review plus the recorded
    identity decision and refuses anything that does not match: a retargeted `person_ref`,
    fabricated role content or evidence, an ambiguous identity, or a tampered decision file.
    """
    saved, review, decision_sha = load_decision(role_decision['decision_path'])
    if decision_sha != role_decision['decision_sha256']:
        raise ValueError('identity decision changed since the role decision was recorded; regenerate')
    if saved.get('review_sha256') != role_decision['review_sha256']:
        raise ValueError('review changed since role decision was recorded; regenerate')

    # confirmed_role_targets re-checks identity_status and refuses ambiguous rows itself.
    targets = {decision['proposal_id']: (decision, proposal)
               for decision, proposal in confirmed_role_targets(saved, review)}
    entry = targets.get(row['proposal_id'])
    if entry is None:
        raise ValueError('role decision references a proposal with no confirmed identity approval')
    decision, proposal = entry

    if decision['person_ref'] != row['person_ref']:
        raise ValueError('role decision target does not match the confirmed identity; refusing to apply')
    if row.get('org_id') != review['org_id']:
        raise ValueError('role decision organisation does not match the review')
    if not any(row['person_ref'] == baseline['person_ref'] for baseline in review['baseline']):
        raise ValueError('person_ref is not part of the reviewed PocketBase baseline; refusing to apply')

    # Rebuild the approved content from the review rather than trusting the recorded copy.
    bound = bind_to_review(row, proposal, review['org_id'])
    _, expected_after = validate_row(bound)
    if expected_after is None:
        raise ValueError('row action is not applyable')
    recorded_after = {k: v for k, v in (row.get('after') or {}).items() if k != 'last_checked_at'}
    if recorded_after != expected_after:
        raise ValueError('approved role content does not match the reviewed evidence; refusing to apply')
    expected_before = None
    if row['action'] in ('change_title', 'end_role'):
        expected_before = bound['before_roles'][row['role_index']]
    if row.get('before') != expected_before:
        raise ValueError('approved before-role does not match the reviewed record; refusing to apply')
    if row.get('operation_id') != operation_identity(row['proposal_id'], row['action'], expected_after):
        raise ValueError('operation_id does not match the approved content; refusing to apply')
    return review


def apply_row(row, role_decision, role_decision_sha256, *, client):
    verify_row_against_review(role_decision, row)
    # The baseline MUST be what was observed when the role decision was live-checked, not a fresh
    # read here - a fresh read would only guard the few milliseconds between that read and the
    # transaction, silently accepting a decision recorded against a since-superseded state.
    observed_revisions = role_decision.get('observed_revisions', {})
    observed_roles = role_decision.get('observed_roles', {})
    if row['person_ref'] not in observed_revisions or row['person_ref'] not in observed_roles:
        raise ValueError('role decision was not live-checked for this person; re-run record-role-decisions --live-check')
    # Fail fast (and with a clearer message) when the approved operation cannot even be expressed
    # against the reviewed baseline. The server recomputes the same patch and is the authority;
    # this local copy is kept only to cross-check the size the server reports back.
    expected_roles_count = len(build_patch(observed_roles[row['person_ref']], row))
    payload = {
        'person_id': row['person_ref'], 'org_id': row['org_id'],
        'expected_revision': observed_revisions[row['person_ref']],
        'expected_roles': observed_roles[row['person_ref']],
        'idempotency_key': idempotency_key(role_decision_sha256, row['operation_id']),
        'operation': row['action'], 'before': row['before'], 'after': row['after'],
        'evidence_urls': row['evidence_urls'],
        'role_decision_ref': role_decision.get('role_decision_path', '') + '#' + row['proposal_id'],
    }
    status, body = client.apply_role_decision(payload)
    if status == 401:
        return {'proposal_id': row['proposal_id'], 'outcome': 'not_authorised', 'detail': body}
    if status == 403:
        return {'proposal_id': row['proposal_id'], 'outcome': 'forbidden', 'detail': body}
    if status == 409:
        # A spent idempotency key presented with different content is an operator error needing
        # a fresh review cycle, not an ordinary stale-baseline conflict.
        outcome = 'idempotency_mismatch' if body.get('outcome') == 'idempotency_mismatch' else 'conflict'
        return {'proposal_id': row['proposal_id'], 'outcome': outcome, 'detail': body}
    if status == 200:
        outcome = 'already_applied' if body.get('reused') else 'applied'
        # The server computes the roles array itself, so its reported size is the one independent
        # check the client can make that the applied patch was the approved shape. A mismatch means
        # server and reviewer disagree about what the operation did.
        #
        # This is reported as a DISCREPANCY, not a rejection. By the time the server answers 200 the
        # transaction has committed: the canonical record changed and the audit row says `applied`.
        # Calling that "rejected" would tell the operator a committed write never happened, skip the
        # cache refresh that the change requires, and invite a re-run. The rule is that a committed
        # write is never reported as not-applied - so this still counts as applied (and still
        # refreshes caches) while raising a loud, separately-flagged failure for a human.
        reported = body.get('roles_count')
        if outcome == 'applied' and reported is not None and reported != expected_roles_count:
            return {'proposal_id': row['proposal_id'], 'outcome': 'applied_with_discrepancy',
                    'detail': {'error': 'the write COMMITTED, but the server applied a different '
                                        'number of roles than the approved operation implies; '
                                        'inspect the canonical record and the audit row before '
                                        'any further apply',
                               'expected_roles_count': expected_roles_count,
                               'server_roles_count': reported, 'server_detail': body}}
        return {'proposal_id': row['proposal_id'], 'outcome': outcome, 'detail': body}
    return {'proposal_id': row['proposal_id'], 'outcome': 'rejected', 'detail': body}


def apply_ready(role_decision_path, *, client=None, dry_run=False):
    raw = Path(role_decision_path).read_bytes()
    role_decision = json.loads(raw)
    role_decision_sha256 = digest(raw)
    if role_decision.get('status') != 'ready_for_apply':
        raise ValueError('role decision is not ready_for_apply: ' + str(role_decision.get('status')))
    actionable = [row for row in role_decision['rows'] if row['action'] in TERMINAL_ACTIONS]
    if dry_run:
        return {'mode': 'dry_run', 'would_apply': [row['proposal_id'] for row in actionable]}
    client = client or ReviewerClient.from_env()
    results = [apply_row(row, role_decision, role_decision_sha256, client=client) for row in actionable]
    return {
        'mode': 'apply', 'results': results,
        # `applied_with_discrepancy` counts as applied: the write committed, so the derived caches
        # are stale and must still be refreshed. It is flagged separately rather than folded into
        # `any_rejected`, which would wrongly report a committed change as not having happened.
        'any_applied': any(r['outcome'] in ('applied', 'already_applied',
                                             'applied_with_discrepancy') for r in results),
        'any_conflict': any(r['outcome'] == 'conflict' for r in results),
        'any_rejected': any(r['outcome'] in ('rejected', 'not_authorised', 'forbidden',
                                              'idempotency_mismatch') for r in results),
        'any_discrepancy': any(r['outcome'] == 'applied_with_discrepancy' for r in results),
    }
