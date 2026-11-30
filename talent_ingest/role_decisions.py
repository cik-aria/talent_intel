"""Explicit role decisions, separate from identity approval. No database writes here."""
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4
from .artifacts import atomic_json, utc_now, validate_url
from .decisions import digest, proposal_id, validated_review

ROLE_ACTIONS = ('pending', 'no_role_change', 'reject', 'defer', 'add_role', 'change_title', 'end_role')
TERMINAL_ACTIONS = ('add_role', 'change_title', 'end_role')


def load_decision(decision_path):
    raw = Path(decision_path).read_bytes()
    saved = json.loads(raw)
    if saved.get('authority') != 'pocketbase' or saved.get('schema_version') != 1:
        raise ValueError('legacy or invalid decision record; regenerate from PocketBase')
    review, review_sha = validated_review(saved['review_path'])
    if saved.get('review_sha256') != review_sha:
        raise ValueError('identity decision review hash changed; regenerate decisions')
    return saved, review, digest(raw)


def confirmed_role_targets(saved, review):
    """Confirmed identities whose proposed role differs from the current record."""
    proposals = {proposal_id(p): p for p in review['proposals']}
    targets = []
    for decision in saved['decisions']:
        if decision.get('disposition') != 'confirm_identity':
            continue
        proposal = proposals.get(decision['proposal_id'])
        if proposal is None:
            raise ValueError('decision references unknown proposal; regenerate decisions')
        if proposal['identity_status'] == 'ambiguous':
            raise ValueError('identity is ambiguous; conflicting evidence must remain blocked, not confirmed')
        if proposal['proposed_action'] == 'no_change':
            continue
        targets.append((decision, proposal))
    return targets


def make_role_template(decision_path):
    saved, review, decision_sha = load_decision(decision_path)
    if saved.get('status') not in ('ready_for_role_review',):
        raise ValueError('identity approval incomplete; every proposal must be confirmed or rejected, checks complete')
    rows = []
    for decision, proposal in confirmed_role_targets(saved, review):
        rows.append({
            'proposal_id': decision['proposal_id'],
            'person_ref': decision['person_ref'],
            'org_id': review['org_id'],
            'source_row': proposal['source_row'],
            'before_roles': proposal.get('before_roles', []),
            'comparison_roles': proposal.get('comparison_roles', []),
            'proposed_source_title': proposal.get('proposed_source_title'),
            'action': 'pending',
            'role_index': None,
            'effective_on': '',
            'rationale': '',
            'evidence_urls': [],
        })
    return {
        'schema_version': 1, 'decision_path': str(Path(decision_path).resolve()),
        'decision_sha256': decision_sha, 'reviewer': '', 'rows': rows,
        'not_observed_reference': review.get('not_observed', []),
    }


def required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' is required')


def citations(value):
    if not isinstance(value, list) or not value:
        raise ValueError('evidence URLs required')
    for url in value:
        if not isinstance(url, str):
            raise ValueError('invalid evidence URL')
        validate_url(url)


def effective_date(value):
    if value == 'unknown':
        return value
    required_text(value, 'effective_on')
    try:
        datetime.strptime(value, '%Y-%m-%d')
    except ValueError as exc:
        raise ValueError('effective_on must be an ISO date or the literal "unknown"') from exc
    return value


def role_category_for(section):
    return 'board' if section == 'board' else 'executive'


def build_after(action, row):
    """The identity-bearing content of the approved role, excluding `last_checked_at`.

    Deterministic on purpose: apply time recomputes this from the immutable review proposal plus
    the reviewer's recorded inputs and refuses to apply anything that does not match, so a
    hand-edited role_decision.json cannot smuggle fabricated role content past approval.
    """
    if action == 'add_role':
        return {
            'org_id': row['org_id'], 'role_title': row['source_row']['source_position'],
            'role_category': role_category_for(row['source_row']['section']),
            'source': row['source_row'].get('source_profile_url', ''),
            'is_current': True, 'status': 'current',
            'effective_on': row['effective_on'],
            'evidence_urls': row['evidence_urls'],
        }
    before = row['before_roles'][row['role_index']]
    after = dict(before)
    after.pop('last_checked_at', None)
    if action == 'change_title':
        after.update(role_title=row['source_row']['source_position'], effective_on=row['effective_on'],
                     evidence_urls=row['evidence_urls'])
    elif action == 'end_role':
        after.update(is_current=False, status='ended', effective_to=row['effective_on'],
                     evidence_urls=row['evidence_urls'])
    return after


def bind_to_review(row, proposal, org_id):
    """Replace reviewer-submitted context with the immutable review's own copy.

    The submitted file supplies only decisions (action, role_index, dates, evidence, rationale);
    the source row and the pre-existing roles always come from the hash-verified review.
    """
    return {**row, 'org_id': org_id, 'source_row': proposal['source_row'],
            'before_roles': proposal.get('before_roles', []),
            'comparison_roles': proposal.get('comparison_roles', []),
            'proposed_source_title': proposal.get('proposed_source_title')}


def operation_identity(proposal_id_value, action, after_core):
    return digest(json.dumps({'proposal_id': proposal_id_value, 'action': action, 'after': after_core},
                              sort_keys=True, ensure_ascii=False).encode('utf-8'))


def validate_row(row):
    action = row.get('action')
    if action not in ROLE_ACTIONS:
        raise ValueError('invalid role action: ' + str(action))
    if action == 'pending':
        return False, None
    required_text(row.get('rationale'), 'role decision rationale')
    if action == 'defer':
        return True, None
    if action in ('reject', 'no_role_change'):
        return True, None
    citations(row.get('evidence_urls'))
    effective_date(row.get('effective_on'))
    before_roles = row.get('before_roles', [])
    if action == 'add_role':
        if row.get('role_index') is not None:
            raise ValueError('add_role must not select an existing role_index')
    else:
        index = row.get('role_index')
        if isinstance(index, bool) or not isinstance(index, int) or not (0 <= index < len(before_roles)):
            raise ValueError('change_title/end_role require a valid role_index into before_roles')
    return True, build_after(action, row)


def record_role_decisions(input_path, *, dry_run=False, live_check=False):
    input_raw = Path(input_path).read_bytes()
    spec = json.loads(input_raw)
    if spec.get('schema_version') != 1:
        raise ValueError('unsupported role decision schema')
    saved, review, decision_sha = load_decision(spec['decision_path'])
    if spec.get('decision_sha256') != decision_sha:
        raise ValueError('identity decision changed; regenerate role decision template')
    confirmed = {d['proposal_id']: (d, p) for d, p in confirmed_role_targets(saved, review)}
    rows = spec.get('rows')
    if not isinstance(rows, list) or {r.get('proposal_id') for r in rows} != set(confirmed):
        raise ValueError('role decision rows must match confirmed identity targets exactly')
    actionable_targets = [r.get('person_ref') for r in rows if r.get('action') in TERMINAL_ACTIONS]
    if len(actionable_targets) != len(set(actionable_targets)):
        raise ValueError('one role decision batch cannot apply two role changes to the same person; '
                          'each row applies against an independently observed baseline revision, '
                          'so the second would be rejected as stale by the time the first commits - '
                          'split into separate role-decision cycles')
    complete = True
    has_action = False
    output_rows = []
    now = utc_now()
    for row in rows:
        decision, proposal = confirmed[row['proposal_id']]
        if row.get('person_ref') != decision['person_ref'] or row.get('org_id') != review['org_id']:
            raise ValueError('role decision row does not match its confirmed identity')
        bound = bind_to_review(row, proposal, review['org_id'])
        _, after_core = validate_row(bound)
        if row['action'] == 'pending':
            complete = False
        elif row['action'] == 'defer':
            complete = False
            has_action = True
        else:
            has_action = True
        after = None if after_core is None else {**after_core, 'last_checked_at': now}
        before = None
        if row['action'] in ('change_title', 'end_role'):
            before = bound['before_roles'][row['role_index']]
        output_rows.append({**bound, 'after': after, 'before': before,
                             'operation_id': None if after_core is None else
                             operation_identity(row['proposal_id'], row['action'], after_core)})
    if has_action:
        required_text(spec.get('reviewer'), 'reviewer')
    observed_revisions = {}
    observed_roles = {}
    if live_check:
        from .pocketbase import Client
        client = Client.from_env()
        # Same predicate apply.py uses to select actionable rows (TERMINAL_ACTIONS), not "has an
        # after" - keeping both sides reading one definition avoids them silently diverging.
        for row in output_rows:
            if row['action'] not in TERMINAL_ACTIONS:
                continue
            response = client.get_json('/api/collections/people/records/' + row['person_ref'], {})
            observed_revisions[row['person_ref']] = response.get('revision') or 0
            # The roles content observed at review time IS the baseline apply compares against.
            # The revision counter alone cannot see edits made through any other write path.
            observed_roles[row['person_ref']] = response.get('roles') or []
    result = {
        'schema_version': 1, 'created_at': utc_now(), 'authority': 'pocketbase',
        'reviewer': spec.get('reviewer', ''), 'decision_path': str(Path(spec['decision_path']).resolve()),
        'decision_sha256': decision_sha, 'review_path': saved['review_path'], 'review_sha256': saved['review_sha256'],
        'org_id': review['org_id'], 'rows': output_rows,
        'observed_revisions': observed_revisions, 'observed_roles': observed_roles,
        'status': ('ready_for_apply' if (complete and live_check) else 'pending_live_recheck' if complete else 'pending_review'),
        'input_sha256': digest(input_raw), 'mode': 'dry_run' if dry_run else 'record',
    }
    if not dry_run:
        path = Path(spec['decision_path']).resolve().parent / 'role_decisions' / uuid4().hex / 'role_decision.json'
        result['role_decision_path'] = str(path)
        atomic_json(path, result)
    return result
