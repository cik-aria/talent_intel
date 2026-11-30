"""Pure appointment proposals; identity, evidence certification and writes stay upstream/downstream."""
from copy import deepcopy
from datetime import date
import re
from .entity_apply import CONTRACT, validate_operation
from .partial_dates import (
    comparable as _comparable,
    date_fields as _date_fields,
    is_definitely_past_or_present as _is_definitely_past_or_present,
    is_future as _is_future,
    parse_effective as _parse_effective,
    partial_before as _partial_before,
    partial_equal as _partial_equal,
    record_partial as _record_partial,
)
from .source_registry import fingerprint


def plan_history(observation, histories, *, as_of):
    """Consume resolved IDs plus an explicit event; return an uncertified proposal only.

    `histories` must be the complete canonical snapshot supplied by the caller.
    This function cannot certify that completeness, source truth or identity resolution.
    Unknown dates and unsupported corrections are held, never guessed.
    """
    base = {'certification': 'pending', 'database_update': 'not_applied'}
    def hold(reason):
        return {**base, 'outcome': 'held', 'reason': reason}
    if type(as_of) is not date:
        raise ValueError('as_of must be a date')
    if not isinstance(observation, dict) or not isinstance(histories, list):
        raise ValueError('observation and complete history list required')
    allowed = {'event','person','company','role_title','effective_date','episode_id','expected_revision','evidence','concurrent'}
    if set(observation) - allowed:
        return hold('unsupported_observation_fields')
    if 'concurrent' in observation and type(observation['concurrent']) is not bool:
        return hold('invalid_concurrent_flag')
    concurrent = observation.get('concurrent', False)
    if any(not isinstance(observation.get(k), str) or not re.fullmatch('[a-z0-9]{15}', observation[k]) for k in ('person','company')):
        return hold('resolved_entity_ids_required')
    refs = observation.get('evidence')
    if not isinstance(refs,list) or not refs:
        return hold('evidence_required')
    for ref in refs:
        if (not isinstance(ref,dict) or set(ref) != {'source','quote','quote_start','quote_end'}
                or not isinstance(ref['source'],str) or not re.fullmatch('[a-z0-9]{15}',ref['source'])
                or not isinstance(ref['quote'],str) or not ref['quote'].strip()
                or type(ref['quote_start']) is not int or type(ref['quote_end']) is not int
                or ref['quote_start'] < 0 or ref['quote_end']-ref['quote_start'] != len(ref['quote'])):
            return hold('invalid_evidence_reference')
    try:
        effective = _parse_effective(observation.get('effective_date'))
    except ValueError:
        return hold('valid_effective_date_required')
    event = observation.get('event')
    if event not in {'appointment','departure','correction'}:
        return hold('explicit_supported_event_required')
    title = observation.get('role_title')
    if not isinstance(title,str) or not title.strip():
        return hold('raw_role_title_required')
    ids = [r.get('id') for r in histories if isinstance(r,dict)]
    if len(ids) != len(histories) or any(not isinstance(i,str) or not re.fullmatch('[a-z0-9]{15}',i) for i in ids) or len(ids) != len(set(ids)):
        return hold('invalid_history_snapshot')
    related = [r for r in histories if r.get('person') == observation['person'] and r.get('company') == observation['company']]
    episode_id = observation.get('episode_id','')
    target = next((r for r in histories if r['id'] == episode_id),None) if episode_id else None
    if episode_id and (target is None or target not in related):
        return hold('episode_subject_mismatch')
    if target and target.get('is_manually_edited'):
        return hold('manual_episode_protected')
    if target and (type(observation.get('expected_revision')) is not int or observation['expected_revision'] != target.get('revision')):
        return hold('episode_revision_required_or_stale')
    def existing(row):
        if row.get('is_manually_edited'):
            return hold('manual_episode_protected')
        if row.get('appointment_status') not in {'current','future','ended'}:
            return hold('episode_status_uncertain')
        if row.get('appointment_status') == 'future' and not _is_future(effective, as_of):
            if not _is_definitely_past_or_present(effective, as_of):
                # as_of falls strictly inside the observation's own possible range (e.g.
                # effective='2026', as_of=2026-01-02): the recorded future start may or may not
                # have arrived yet - this is genuinely uncertain, not "probably arrived", so it
                # holds rather than confirming a status that might still be wrong. An
                # independently certified current-role statement (a fresh observation whose own
                # date is unambiguously at/after as_of) is what resolves this, not a guess here.
                return hold('appointment_status_uncertain_for_partial_date')
            # The recorded future start date has definitely arrived (or passed): this is the
            # passage of time confirming what was already recorded, not new evidence of a
            # different episode, so it proposes confirm_appointment (status only) rather than
            # reopening title/date via update_history or minting a duplicate create_history
            # episode.
            return proposal('confirm_appointment', dict(appointment_status='current'), row)
        return {**base,'outcome':'existing','reason':'exact_episode_observed','episode_id':row['id']}
    def proposal(operation, fields, row=None):
        op = dict(version=CONTRACT['version'],operation=operation,target=row['id'] if row else '',
                  expected_revision=row.get('revision') if row else 0,fields=fields)
        validate_operation(op)
        return {**base,'outcome':'proposed','operation':op,'evidence':deepcopy(refs),
                'baseline_fingerprint':fingerprint(sorted(histories,key=lambda r:r['id'])),'observation_fingerprint':fingerprint(observation),
                'affected_person_id':observation['person']}
    if event == 'correction':
        # Mirrors departure's explicit-target requirement: a correction never guesses which
        # episode it applies to. It edits the episode's own title/start in place via
        # update_history - it must not change person/company/appointment_status, which stay
        # create_history/end_history's domain. A correction's effective date may be a REFINED
        # precision from what's currently stored (e.g. stored 'year' -> corrected 'month') -
        # that is exactly how a later, more detailed source narrows an episode's date, and it
        # flows through the same update_history operation as a plain title/value fix.
        if target is None:
            return hold('explicit_episode_required_for_correction')
        if target.get('appointment_status') in ('current','ended') and not _is_definitely_past_or_present(effective, as_of):
            return hold('correction_start_uncertain_or_future')
        current_start = _record_partial(target,'start')
        if current_start is None:
            return hold('correction_requires_known_start')
        if _partial_equal(current_start, effective) and target.get('role_title') == title:
            return existing(target)
        if any(r['id'] != target['id'] and _partial_equal(_record_partial(r,'start'), effective)
               and r.get('role_title') == title for r in related):
            return hold('ambiguous_episode')
        # A 'current'/'ended' target whose corrected start straddles or is ahead of as_of already
        # held above (correction_start_uncertain_or_future), before current_start was even read -
        # a 'current' record next to an uncertain start is refused there, not here.
        return proposal('update_history', dict(role_title=title, role_title_raw=title,
            **_date_fields('start', effective)), target)
    if event == 'departure':
        if target is None:
            return hold('explicit_episode_required_for_departure')
        start = _record_partial(target,'start')
        # Ordering against the episode's own start, and against as_of, is only safe when
        # comparable (departure date and start date at the same precision) - see _comparable's
        # docstring. "Not definitely past/present" catches both a departure date that is clearly
        # still ahead of as_of AND one whose possible range merely straddles as_of (e.g.
        # effective_date='2026' observed as of 2026-01-02) - the latter is genuinely uncertain
        # whether the departure has actually happened yet, not "probably has", so it holds too.
        if start is None or not _comparable(start, effective) or _partial_before(effective, start) or not _is_definitely_past_or_present(effective, as_of):
            return hold('departure_date_uncertain_or_future')
        if target.get('role_title') != title:
            return hold('departure_role_conflict')
        if target.get('appointment_status') == 'ended':
            return existing(target) if _partial_equal(_record_partial(target,'end'), effective) else hold('departure_date_conflict')
        if target.get('appointment_status') != 'current':
            return hold('departure_status_uncertain')
        return proposal('end_history', dict(appointment_status='ended', **_date_fields('end', effective)), target)
    if target:
        if not _partial_equal(_record_partial(target,'start'), effective) or target.get('role_title') != title:
            return hold('episode_correction_requires_contract')
        return existing(target)
    if any(_record_partial(r,'start') is None for r in related):
        return hold('ambiguous_episode_dates_or_title')
    exact = [r for r in related if _partial_equal(_record_partial(r,'start'), effective) and r.get('role_title') == title]
    if len(exact) > 1:
        return hold('ambiguous_episode')
    if exact:
        return existing(exact[0])
    for row in related:
        start = _record_partial(row,'start')
        if _partial_equal(start, effective):
            return hold('ambiguous_episode_dates_or_title')
        if row.get('role_title') == title and not _comparable(start, effective):
            # Same title, but the stored and observed dates were recorded at different
            # precisions (e.g. stored 'year', observed 'month') and so cannot be safely
            # compared: this might be the same episode now described in more detail, or a
            # genuinely different tenure. An implicit appointment observation never guesses
            # which - resubmit as an explicit 'correction' against this episode's ID to refine
            # or confirm it (see the correction branch above, which handles exactly that).
            return hold('episode_precision_mismatch_requires_correction')
        if row.get('role_title') != title and row.get('appointment_status') != 'ended':
            # Without explicit concurrent evidence this is genuinely ambiguous - promotion
            # (the old role ends) and concurrency (both roles stand) look identical from an
            # appointment observation alone, so it holds rather than guessing either way.
            # Explicit concurrent=True evidence resolves the ambiguity in one direction only:
            # the existing active role is left untouched (never ended/overwritten here), and a
            # second, separate episode is proposed alongside it.
            if not concurrent:
                return hold('current_episode_role_conflict')
            continue
        if row.get('role_title') == title:
            end = _record_partial(row,'end')
            if (row.get('appointment_status') != 'ended' or end is None
                    or not _comparable(end, effective) or not _partial_before(end, effective)):
                return hold('same_role_episode_overlap')
    if _is_future(effective, as_of):
        appointment_status = 'future'
    elif _is_definitely_past_or_present(effective, as_of):
        appointment_status = 'current'
    else:
        # as_of falls strictly inside the observation's own possible range (e.g.
        # effective_date='2026', as_of=2026-01-02): whether the appointment has actually started
        # yet is genuinely uncertain, not "probably current" - hold rather than guess either way.
        return hold('appointment_status_uncertain_for_partial_date')
    fields = dict(person=observation['person'],company=observation['company'],role_title=title,
                  role_title_raw=title, **_date_fields('start', effective),
                  appointment_status=appointment_status)
    if concurrent:
        fields['concurrent'] = 'true'
    return proposal('create_history',fields)
