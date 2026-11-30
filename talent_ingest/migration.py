"""Historical inventory and lossless shadow migration; never a live ETL authority."""
from collections import Counter, defaultdict
from copy import deepcopy
import json
from pathlib import Path
import re

from talent_ingest.pocketbase import checksum
from talent_ingest.artifacts import atomic_json


def validate_snapshot(data):
    if data.get('kind') != 'pb_snapshot' or data.get('authority') != 'pocketbase' or data.get('schema_version') != 1:
        raise ValueError('PocketBase snapshot required')
    if checksum({k: v for k, v in data.items() if k != 'sha256'}) != data.get('sha256'):
        raise ValueError('snapshot checksum mismatch')
    collections = data.get('collections', {})
    for name in ('people', 'organisations', 'deletions'):
        rows = collections.get(name)
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get('id') for r in rows):
            raise ValueError('invalid collection: ' + name)
        ids = [r['id'] for r in rows]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate native ID in ' + name)


def load_historical_snapshot(path):
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding='utf-8'))
    if path.name == 'latest.json':
        target = Path(data['snapshot_path']).resolve()
        if not target.is_relative_to(path.parent):
            raise ValueError('snapshot pointer escapes cache')
        result = load_historical_snapshot(target)
        if result['sha256'] != data['sha256']:
            raise ValueError('pointer checksum mismatch')
        return result
    validate_snapshot(data)
    return data


def stable_id(*parts):
    return checksum(list(parts))[:15]


def integer(value, low, high):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str) and not re.fullmatch(r'\d+', value):
        return None
    try:
        number = int(value)
        if isinstance(value, float) and value != number:
            return None
        return number if low <= number <= high else None
    except (ValueError, TypeError, OverflowError):
        return None


def date_fields(role, prefix, legacy):
    raw_year, raw_month = role.get('year_' + legacy), role.get('month_' + legacy)
    year, month = integer(raw_year, 1, 9999), integer(raw_month, 1, 12)
    invalid = (raw_year not in (None, '') and year is None) or (raw_month not in (None, '') and month is None)
    if month is not None and year is None:
        invalid = True
    precision = 'unknown' if year is None else 'month' if month else 'year'
    if role.get('year_' + legacy + '_precision') == 'estimated_year' and year:
        precision = 'estimated_year'
    return {prefix + '_year': year or 0, prefix + '_month': month or 0,
            prefix + '_day': 0, prefix + '_precision': precision}, invalid


def text(value):
    return value if isinstance(value, str) else ''


def history_row(snapshot_hash, person, ordinal, role, orgs):
    key = checksum([snapshot_hash, person['id'], ordinal, checksum(role)])
    matches = orgs.get(role.get('org_id'), []) if isinstance(role.get('org_id'), str) else []
    start, invalid_start = date_fields(role, 'start', 'from')
    end, invalid_end = date_fields(role, 'end', 'to')
    invalid_order = (start['start_year'] and end['end_year'] and
                     (start['start_year'], start['start_month']) > (end['end_year'], end['end_month'] or 12))
    current = role.get('is_current')
    status = role.get('status')
    appointment = 'uncertain'
    if not (invalid_start or invalid_end or invalid_order):
        if status in ('active', 'current', 'ongoing') and current is True and not role.get('year_to'):
            appointment = 'current'
        elif status == 'ended' and current is False:
            appointment = 'ended'
    row = {'id': stable_id('history', key), 'person': person['id'],
           'company': matches[0]['id'] if len(matches) == 1 else '',
           'company_resolution': 'resolved' if len(matches) == 1 else 'ambiguous' if matches else 'unresolved',
           'company_name_raw': text(role.get('organization')), 'role_title_raw': text(role.get('role_title')),
           'role_title': text(role.get('role_title')), 'migration_key': key,
           'appointment_status': appointment, 'verification_status': 'legacy_unverified',
           'first_observed_at': '', 'last_verified_at': '', 'revision': 0,
           'is_manually_edited': person.get('is_manually_edited') is True,
           'legacy_payload': deepcopy(role), **start, **end}
    for flag in ('primary_role', 'concurrent'):
        row[flag] = 'true' if role.get(flag) is True else 'false' if role.get(flag) is False else 'unknown'
    for name in ('role_category', 'role_subcategory', 'seniority', 'employment_type', 'scope', 'move_type', 'sector_transition', 'notes'):
        row[name] = text(role.get(name))
    return row


def build_manifest(snapshot):
    validate_snapshot(snapshot)
    orgs = defaultdict(list)
    for org in snapshot['collections']['organisations']:
        if isinstance(org.get('org_id'), str) and org['org_id']:
            orgs[org['org_id']].append(org)
    histories, exceptions = [], []
    counts = Counter(role_items=0, missing_org_id=0, dangling_org_id=0, ambiguous_org_id=0,
                     valid_org_id=0, malformed_items=0, malformed_containers=0)
    people = sorted(snapshot['collections']['people'], key=lambda p: p['id'])
    for person in people:
        roles = person.get('roles', [])
        if not isinstance(roles, list):
            exceptions.append({'person': person['id'], 'ordinal': None, 'reason': 'roles_not_array', 'raw_value': deepcopy(roles)})
            counts['malformed_containers'] += 1
            continue
        for ordinal, role in enumerate(roles):
            counts['role_items'] += 1
            if not isinstance(role, dict):
                exceptions.append({'person': person['id'], 'ordinal': ordinal, 'reason': 'role_not_object', 'raw_value': deepcopy(role)})
                counts['malformed_items'] += 1
                continue
            histories.append(history_row(snapshot['sha256'], person, ordinal, role, orgs))
            org_id = role.get('org_id')
            matches = orgs.get(org_id, []) if isinstance(org_id, str) else []
            counts['missing_org_id' if not org_id else 'dangling_org_id' if not matches else 'ambiguous_org_id' if len(matches) > 1 else 'valid_org_id'] += 1
    ids = [h['id'] for h in histories]
    if len(ids) != len(set(ids)):
        raise ValueError('derived history ID collision')
    if len(histories) + counts['malformed_items'] != counts['role_items']:
        raise ValueError('incomplete role accounting')
    summary = dict(counts, people=len(people), organisations=len(snapshot['collections']['organisations']),
                   histories=len(histories), exceptions=len(exceptions),
                   duplicate_org_codes=sum(len(v) > 1 for v in orgs.values()))
    result = {'version': 1, 'kind': 'relational_shadow_manifest', 'authority_mode': 'legacy',
              'snapshot_sha256': snapshot['sha256'], 'source_fetched_at': snapshot['fetched_at'],
              'summary': summary, 'histories': histories, 'exceptions': exceptions,
              'legacy_people': deepcopy(people),
              'legacy_organisations': deepcopy(snapshot['collections']['organisations'])}
    result['sha256'] = checksum(result)
    return result


def validate_manifest(manifest, snapshot=None):
    if manifest.get('kind') != 'relational_shadow_manifest' or manifest.get('version') != 1:
        raise ValueError('unsupported migration manifest')
    if checksum({k: v for k, v in manifest.items() if k != 'sha256'}) != manifest.get('sha256'):
        raise ValueError('manifest checksum mismatch')
    if snapshot is not None and build_manifest(snapshot) != manifest:
        raise ValueError('manifest no longer matches source snapshot')


def save_bundle(snapshot, output):
    manifest = build_manifest(snapshot)
    output = Path(output)
    path = output / 'manifest.json'
    if path.exists():
        existing = json.loads(path.read_text(encoding='utf-8'))
        validate_manifest(existing, snapshot)
        if existing != manifest:
            raise ValueError('existing manifest differs; never overwrite migration identity')
    else:
        output.mkdir(parents=True, exist_ok=True)
        atomic_json(output / 'snapshot.json', snapshot)
        atomic_json(path, manifest)
    atomic_json(output / 'inventory.json', {'snapshot_sha256': snapshot['sha256'], 'manifest_sha256': manifest['sha256'], **manifest['summary']})
    return manifest


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def person_payload(manifest, person, histories, exceptions, current):
    key = checksum([manifest['sha256'], person['id']])
    source_id = stable_id('source', manifest['snapshot_sha256'])
    entries = []
    for row in histories:
        evidence_key = checksum(['legacy', row['migration_key']])
        entries.append({'record': row, 'legacy_payload_json': encoded(row['legacy_payload']),
                        'evidence_id': stable_id('evidence', evidence_key), 'evidence_key': evidence_key})
    payload = {'batch_id': stable_id('batch', manifest['snapshot_sha256']),
               'manifest_sha256': manifest['sha256'], 'source_id': source_id,
               'person_id': person['id'], 'checkpoint_key': key,
               'checkpoint_id': stable_id('checkpoint', key),
               'expected_updated': current.get('updated', ''),
               'expected_roles_json': encoded(current.get('roles')),
               'legacy_person_json': encoded(person), 'exceptions': exceptions, 'histories': entries}
    # Baseline timestamps are a dispatch guard, not a new operation identity on retry.
    payload['payload_sha256'] = checksum({k:v for k,v in payload.items() if k not in ('expected_updated', 'expected_roles_json')})
    return payload


def ensure_record(client, collection, record):
    path = '/api/collections/' + collection + '/records/' + record['id']
    existing = client.request('GET', path, allow_missing=True)
    if existing is not None:
        if any(existing.get(k) != v for k,v in record.items()):
            raise ValueError('existing migration record differs: ' + collection)
        return
    client.request('POST', '/api/collections/' + collection + '/records', record)


def backfill(client, manifest, snapshot, after_person=None):
    validate_manifest(manifest, snapshot)
    client.assert_sandbox()
    current_people = {p['id']: p for p in client.records('people')}
    current_orgs = {p['id']: p for p in client.records('organisations')}
    for org in manifest['legacy_organisations']:
        if org['id'] not in current_orgs or current_orgs[org['id']].get('org_id') != org.get('org_id'):
            raise ValueError('company baseline changed; restore correct snapshot')
    for person in manifest['legacy_people']:
        current = current_people.get(person['id'])
        if current is None or checksum(current.get('roles')) != checksum(person.get('roles')):
            raise ValueError('person baseline changed; no backfill applied')
    batch_id = stable_id('batch', manifest['snapshot_sha256'])
    ensure_record(client, 'migration_batches', {'id': batch_id, 'snapshot_sha256': manifest['snapshot_sha256'],
                  'manifest_sha256': manifest['sha256'], 'authority_mode': 'legacy', 'summary': manifest['summary']})
    ensure_record(client, 'sources', {'id': stable_id('source', manifest['snapshot_sha256']),
                  'source_kind': 'legacy_import', 'content_sha256': manifest['snapshot_sha256'],
                  'artifact_key': 'legacy/' + manifest['snapshot_sha256'],
                  'capture_key': 'legacy:' + manifest['snapshot_sha256'], 'capture_status': 'legacy_unverified'})
    histories = defaultdict(list); exceptions = defaultdict(list)
    for h in manifest['histories']: histories[h['person']].append(h)
    for e in manifest['exceptions']: exceptions[e['person']].append(e)
    counts = Counter(applied=0, already_applied=0)
    for person in manifest['legacy_people']:
        payload = person_payload(manifest, person, histories[person['id']], exceptions[person['id']], current_people[person['id']])
        result = client.request('POST', '/api/talent/migration/shadow-person', payload)
        if result.get('outcome') not in ('applied', 'already_applied') or result.get('histories') != len(histories[person['id']]):
            raise RuntimeError('unexpected response; checkpoint may have committed, rerun original manifest')
        counts[result['outcome']] += 1
        if after_person: after_person(person['id'], dict(counts))
    return dict(counts, authority_mode='legacy')


def js_projection(value):
    # Only convenience JSON passes through the JSVM; exact archives stay strings.
    if isinstance(value, bool): return value
    if isinstance(value, int) and abs(value) > 2 ** 53: return int(float(value))
    if isinstance(value, list): return [js_projection(v) for v in value]
    if isinstance(value, dict): return {k: js_projection(v) for k,v in value.items()}
    return value


def require_fields(actual, expected, label):
    if actual is None or any(actual.get(k) != v for k,v in expected.items()):
        raise ValueError('missing or changed ' + label)


def verify_backfill(client, manifest, snapshot):
    validate_manifest(manifest, snapshot)
    client.assert_sandbox()
    batch_id = stable_id('batch', manifest['snapshot_sha256'])
    source_id = stable_id('source', manifest['snapshot_sha256'])
    batch = client.request('GET', '/api/collections/migration_batches/records/' + batch_id, allow_missing=True)
    require_fields(batch, {'id': batch_id, 'snapshot_sha256': manifest['snapshot_sha256'],
                   'manifest_sha256': manifest['sha256'], 'authority_mode': 'legacy',
                   'summary': manifest['summary']}, 'migration batch binding')
    source = client.request('GET', '/api/collections/sources/records/' + source_id, allow_missing=True)
    require_fields(source, {'id': source_id, 'source_kind': 'legacy_import',
                   'content_sha256': manifest['snapshot_sha256'], 'artifact_key': 'legacy/' + manifest['snapshot_sha256'],
                   'capture_key': 'legacy:' + manifest['snapshot_sha256'], 'capture_status': 'legacy_unverified',
                   'fetched_at': '', 'published_at': ''}, 'legacy source binding')
    history = {h['id']: h for h in client.records('person_history')}
    evidence = {e['id']: e for e in client.records('record_evidence')}
    checkpoints = {c['id']: c for c in client.records('migration_checkpoints')}
    by_person = defaultdict(list); exceptions = defaultdict(list)
    for h in manifest['histories']: by_person[h['person']].append(h)
    for e in manifest['exceptions']: exceptions[e['person']].append(e)
    for expected in manifest['histories']:
        actual = history.get(expected['id'])
        if actual is None:
            raise ValueError('missing or changed raw history payload')
        require_fields(actual, {'legacy_payload_json': encoded(expected['legacy_payload'])}, 'raw history archive')
        require_fields(actual, js_projection(expected), 'history fields')
        evidence_key = checksum(['legacy', expected['migration_key']])
        evidence_id = stable_id('evidence', evidence_key)
        require_fields(evidence.get(evidence_id), {'id': evidence_id, 'source': source_id,
                       'history': expected['id'], 'person': '', 'company': '', 'risk': '', 'alias': '', 'membership': '',
                       'field_path': 'legacy_payload', 'raw_value': js_projection(expected['legacy_payload']),
                       'claim_status': 'legacy_unverified', 'extraction_method': 'shadow_migration',
                       'extraction_version': '1', 'dedup_key': evidence_key, 'quote': '', 'observed_at': ''}, 'legacy evidence')
    for person in manifest['legacy_people']:
        payload = person_payload(manifest, person, by_person[person['id']], exceptions[person['id']], person)
        require_fields(checkpoints.get(payload['checkpoint_id']), {
                       'id': payload['checkpoint_id'], 'batch': batch_id, 'person': person['id'],
                       'checkpoint_key': payload['checkpoint_key'], 'payload_sha256': payload['payload_sha256'],
                       'history_count': len(by_person[person['id']]), 'legacy_person_json': encoded(person),
                       'exceptions': js_projection(exceptions[person['id']])}, 'migration checkpoint')
    expected_keys = {e['migration_key'] for e in manifest['histories']}
    related = [h for h in history.values() if h.get('migration_key') in expected_keys]
    if len(related) != len(manifest['histories']): raise ValueError('history count mismatch')
    if sum(c['batch'] == batch_id for c in checkpoints.values()) != len(manifest['legacy_people']):
        raise ValueError('checkpoint count mismatch')
    if sum(e['source'] == source_id and e['extraction_method'] == 'shadow_migration' for e in evidence.values()) != len(manifest['histories']):
        raise ValueError('legacy evidence count mismatch')
    return {'verified_people': len(manifest['legacy_people']), 'verified_histories': len(manifest['histories']),
            'authority_mode': 'legacy', 'raw_payloads_recoverable': True}
