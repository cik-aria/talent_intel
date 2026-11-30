"""Build risk-event proposals from evidenced observations.

Identity resolution, evidence certification and database writes are handled
by callers. Allegations, investigations and findings remain distinct states.
This module does not discover sources or infer a clean scan from missing events."""
from copy import deepcopy
import re
from .entity_apply import CONTRACT, validate_operation
from .partial_dates import date_fields, is_definitely_past_or_present, parse_effective
from .source_registry import fingerprint

CASE_STATUSES = ('alleged', 'investigating', 'confirmed_finding', 'dismissed', 'resolved')

# Forward-only state machine. A status is only ever reached via an explicit, evidenced
# observation naming it directly - this module never infers one status from another - but which
# PRIOR statuses that target is reachable from is still bounded, so "no allegation promoted to
# finding" holds structurally: confirmed_finding is reachable only from alleged or investigating,
# resolved only from confirmed_finding, and dismissed/resolved are terminal - reopening a closed
# case is a distinct decision this planner refuses to guess at (hold, not silently disallow-only;
# see plan_risk's target branch).
_ALLOWED_TRANSITIONS = {
    'alleged': {'investigating', 'confirmed_finding', 'dismissed'},
    'investigating': {'confirmed_finding', 'dismissed'},
    'confirmed_finding': {'resolved', 'dismissed'},
    'dismissed': set(),
    'resolved': set(),
}


def _valid_ref(ref):
    return (isinstance(ref, dict) and set(ref) == {'source', 'quote', 'quote_start', 'quote_end'}
            and isinstance(ref['source'], str) and re.fullmatch('[a-z0-9]{15}', ref['source'])
            and isinstance(ref['quote'], str) and bool(ref['quote'].strip())
            and type(ref['quote_start']) is int and type(ref['quote_end']) is int
            and ref['quote_start'] >= 0 and ref['quote_end'] - ref['quote_start'] == len(ref['quote']))


def plan_risk(observation, risk_records, *, as_of):
    """Consume an explicit target case_status plus resolved IDs; return an uncertified proposal
    only. `risk_records` must be the complete canonical snapshot of cases involving this
    person/company, supplied by the caller. This function cannot certify that completeness,
    source truth or identity resolution. Unknown/ambiguous cases hold, never guessed.
    """
    base = {'certification': 'pending', 'database_update': 'not_applied'}
    def hold(reason):
        return {**base, 'outcome': 'held', 'reason': reason}
    if not isinstance(observation, dict) or not isinstance(risk_records, list):
        raise ValueError('observation and complete risk snapshot required')
    allowed = {'case_status', 'person', 'company', 'category', 'summary', 'event_date',
               'case_id', 'expected_revision', 'evidence'}
    if set(observation) - allowed:
        return hold('unsupported_observation_fields')
    for key in ('person', 'company'):
        if key in observation and observation[key] and (
                not isinstance(observation[key], str) or not re.fullmatch('[a-z0-9]{15}', observation[key])):
            return hold('invalid_related_id')
    person = observation.get('person', '') or ''
    company = observation.get('company', '') or ''
    if not person and not company:
        return hold('risk_needs_entity_relation')
    refs = observation.get('evidence')
    if not isinstance(refs, list) or not refs or not all(_valid_ref(r) for r in refs):
        return hold('invalid_evidence_reference' if refs else 'evidence_required')
    case_status = observation.get('case_status')
    if case_status not in CASE_STATUSES:
        return hold('explicit_case_status_required')
    category = observation.get('category')
    if not isinstance(category, str) or not category.strip():
        return hold('category_required')
    summary = observation.get('summary')
    if not isinstance(summary, str) or not summary.strip():
        return hold('summary_required')
    event = None
    if 'event_date' in observation:
        try:
            event = parse_effective(observation['event_date'])
        except ValueError:
            return hold('valid_event_date_required')
        if not is_definitely_past_or_present(event, as_of):
            # Catches both a genuinely future event_date and one whose possible range merely
            # straddles as_of (e.g. event_date='2026' observed as of 2026-01-02) - the latter is
            # uncertain whether the event has actually happened yet, not "probably has".
            return hold('event_date_cannot_be_future')
    ids = [r.get('id') for r in risk_records if isinstance(r, dict)]
    if (len(ids) != len(risk_records)
            or any(not isinstance(i, str) or not re.fullmatch('[a-z0-9]{15}', i) for i in ids)
            or len(ids) != len(set(ids))):
        return hold('invalid_risk_snapshot')
    related = [r for r in risk_records
               if (not person or r.get('person') == person) and (not company or r.get('company') == company)]
    case_id = observation.get('case_id', '')
    target = next((r for r in risk_records if r['id'] == case_id), None) if case_id else None
    if case_id and (target is None or target not in related):
        return hold('case_subject_mismatch')
    if target and target.get('is_manually_edited'):
        return hold('manual_case_protected')
    if target and (type(observation.get('expected_revision')) is not int
                   or observation['expected_revision'] != target.get('revision')):
        return hold('case_revision_required_or_stale')

    def proposal(fields, row=None):
        op = dict(version=CONTRACT['version'], operation='record_risk', target=row['id'] if row else '',
                  expected_revision=row.get('revision') if row else 0, fields=fields)
        validate_operation(op)
        return {**base, 'outcome': 'proposed', 'operation': op, 'evidence': deepcopy(refs),
                'baseline_fingerprint': fingerprint(sorted(risk_records, key=lambda r: r['id'])),
                'observation_fingerprint': fingerprint(observation)}

    def fields_for(row=None):
        built = dict(category=category, summary=summary, case_status=case_status)
        # entity_apply.validate_operation requires at least one relation field to be present
        # in EVERY record_risk call's fields, update or create - not merely present on the
        # target - so an update resupplies the (already-verified-unchanged) relation too.
        if person:
            built['person'] = person
        if company:
            built['company'] = company
        if event:
            built.update(date_fields('event', event))
        return built

    if target is not None:
        # The same relation/episode-identity rule entity_apply already enforces server-side for
        # person_history applies here too: an existing case's subject and category cannot be
        # silently reassigned through a status-transition observation.
        if person and target.get('person') and person != target.get('person'):
            return hold('case_subject_mismatch')
        if company and target.get('company') and company != target.get('company'):
            return hold('case_subject_mismatch')
        if category != target.get('category'):
            return hold('case_category_cannot_be_reassigned')
        current_status = target.get('case_status')
        if current_status not in CASE_STATUSES:
            return hold('case_status_uncertain')
        if current_status == case_status:
            # A re-observation confirming the same status is a no-op, not a summary correction -
            # a genuine summary-only correction without a status change is out of this bounded
            # pass's scope (see module docstring).
            return {**base, 'outcome': 'existing', 'reason': 'case_status_unchanged', 'case_id': target['id']}
        if case_status not in _ALLOWED_TRANSITIONS.get(current_status, set()):
            return hold('unsupported_case_status_transition')
        return proposal(fields_for(target), target)

    # No explicit case_id: this must be a genuinely new case. Never guess whether it continues
    # an existing one - if a non-terminal case already exists for the same person/company/
    # category, the caller must resubmit with that case's explicit ID (mirrors
    # history_updates.py's explicit episode-targeting requirement for any state transition).
    if case_status != 'alleged':
        # "No allegation promoted to finding" also means this planner never lets an observation
        # invent a case that starts already investigating/confirmed/dismissed/resolved out of
        # nothing; those states are only reachable by transitioning an existing, explicitly
        # targeted case through the branch above.
        return hold('new_case_must_start_as_alleged')
    duplicates = [r for r in related
                  if r.get('category') == category and r.get('case_status') not in ('dismissed', 'resolved')]
    if duplicates:
        return hold('possible_duplicate_case_requires_explicit_id')
    return proposal(fields_for())
