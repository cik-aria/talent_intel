"""Check field-level freshness using the original trusted capture timestamp.

Replaying evidence does not renew its age. Canonical updates use the writer."""
from datetime import timedelta
from talent_ingest.artifacts import parse_timestamp
from talent_ingest.source_registry import fingerprint, target_context, TARGETS

POLICY = 'fact-freshness:v1:30d'


def renew(registry, evidence_id, *, now):
    replay = registry.replay_evidence(evidence_id, now=now)
    claim, source, target = replay['claim'], replay['source'], replay['target_record']
    if fingerprint(target[claim['field_path']]) != fingerprint(claim['value']):
        raise ValueError('evidence value differs from canonical fact; use verified writer')
    observed = parse_timestamp(source['fetched_at'])
    key = fingerprint([evidence_id, claim, POLICY])
    return registry.put_immutable('fact_verifications', dict(id=key[:15], verification_key=key,
        **claim['target'], field_key=claim['field_path'], value_fingerprint=fingerprint(claim['value']),
        policy_version=POLICY, evidence=evidence_id, target_context_fingerprint=target_context(target), verified_at=observed.isoformat(),
        valid_until=(observed+timedelta(days=30)).isoformat() if claim['fact_kind']=='current' else '',
        outcome='confirmed', fact_kind=claim['fact_kind'], reason='source_adapter_replay'))


def due_at(verification, *, target_record):
    if verification.get('target_context_fingerprint') != target_context(target_record): return None
    if verification.get('fact_kind') != 'current' or verification.get('outcome') != 'confirmed':
        return None
    return parse_timestamp(verification['verified_at']) + timedelta(days=25)


def status(verifications, target, field, value, *, now, target_record, fact_kind='current'):
    """Classify one exact canonical field/value. Failed attempts do not extend validity.

    Callers must supply trusted PB verification rows, not arbitrary client payloads.
    Conflicts at the latest observation take precedence over success at that time.
    """
    if len(target) != 1 or not set(target) <= TARGETS.keys() or fact_kind not in ('current', 'historical'):
        raise ValueError('invalid fact selector')
    if target_record.get('id') != next(iter(target.values())) or field not in target_record or fingerprint(target_record[field]) != fingerprint(value):
        return 'unverified'
    candidates = []
    for row in verifications:
        if (row.get('target_context_fingerprint') != target_context(target_record) or
            {k: row[k] for k in TARGETS if row.get(k)} != target or row.get('field_key') != field or
            row.get('value_fingerprint') != fingerprint(value) or row.get('fact_kind') != fact_kind or
            row.get('policy_version') != POLICY):
            continue
        try:
            observed = parse_timestamp(row['verified_at'])
            if observed > now: continue
            outcome = row['outcome']
            if outcome not in ('confirmed', 'disputed', 'expired'): continue
            if outcome == 'confirmed' and fact_kind == 'current':
                if parse_timestamp(row['valid_until']) != observed + timedelta(days=30): continue
            if fact_kind == 'historical' and row.get('valid_until'): continue
            candidates.append((observed, row))
        except (ValueError, KeyError, TypeError):
            continue
    if not candidates: return 'unverified'
    latest = max(observed for observed, _ in candidates)
    rows = [row for observed, row in candidates if observed == latest]
    if any(row['outcome'] == 'disputed' for row in rows): return 'disputed'
    if any(row['outcome'] == 'expired' for row in rows): return 'needs_refresh'
    if fact_kind == 'historical': return 'verified_historical'
    return 'current' if now < latest + timedelta(days=30) else 'needs_refresh'
