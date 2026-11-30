"""Load reviewed monthly-scan results into PocketBase: plan, then apply with a ledger.

Only rows the accuracy review proved against this month's official page are loaded:
new people, new roles for existing people, and title changes. Approved duplicate groups
are soft-merged: the duplicate's roles move to the kept record, the duplicate is marked
`merged_into` and listed in `deletions`, and its history rows point at the kept person.
Nothing is deleted. Every write records the record's prior state in the ledger.

    python -m talent_ingest.monthly_load plan  --run var/general_reader/2026-09-all --db <data.db> --scan-date 2026-09-29 --merges <merges.json> --out <plan.json>
    python -m talent_ingest.monthly_load apply --plan <plan.json> --pb http://127.0.0.1:8091 --env .env --ledger <ledger.jsonl>
"""
import argparse
import hashlib
import json
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests

from .general_reader import diff
from .local_verification import classify_role_category, fold_apostrophes, strip_honorifics
from .migration import encoded, history_row, stable_id
from .pocketbase import checksum


def scan_metadata(scan_date, scan_id=None):
    """Validate the capture date and freeze the run identity in the plan."""
    if not isinstance(scan_date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', scan_date):
        raise ValueError('scan_date is required in YYYY-MM-DD format; regenerate older plans')
    datetime.strptime(scan_date, '%Y-%m-%d')
    if scan_id is None:
        scan_id = 'monthly_scan_' + scan_date.replace('-', '')
    if not isinstance(scan_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', scan_id):
        raise ValueError('scan must contain 1-80 letters, digits, underscores or hyphens')
    return {'scan': scan_id, 'scan_date': scan_date}


def validate_plan(plan):
    if not plan.get('scan'):
        raise ValueError('scan is required; regenerate older plans')
    return scan_metadata(plan.get('scan_date'), plan['scan'])


NOTE = 'Listed on the official page'
PARTICLES = {'bin', 'binti', 'bte', 'bt', 'a/l', 'a/p', '@', 'van', 'de', 'der', 'al'}


# Names

def split_name(raw):
    """Page name -> (full_name, honorifics), honorifics being the stripped leading forms of address."""
    text = ' '.join(fold_apostrophes(raw).split())
    rest, changed = text, True
    while changed:
        changed = False
        stripped = strip_honorifics(rest).strip(" .,'")
        if stripped != rest and stripped:
            rest, changed = stripped, True
        lowered = rest.lower()
        for token in diff.EXTRA_PREFIXES:
            if lowered.startswith(token) and len(rest) > len(token) and not rest[len(token)].isalnum():
                rest, changed = rest[len(token):].strip(" .,'"), True
                break
    honorifics = text[:len(text) - len(rest)].strip(" ,")
    return tidy_case(rest), tidy_case(honorifics)


def tidy_case(name):
    """Title-case names printed in capitals; leave mixed-case names as the page wrote them."""
    if not name or name != name.upper():
        return name
    words = []
    for w in name.split():
        low = w.lower()
        words.append(low if low in PARTICLES else "'".join(p.capitalize() for p in w.lower().split("'")))
    return ' '.join(words)


def make_slug(full_name, taken):
    base = re.sub(r'[^a-z0-9]+', '_', diff.base_normalize(full_name).lower()).strip('_') or 'person'
    slug, n = base, 2
    while slug in taken:
        slug, n = f'{base}_{n}', n + 1
    taken.add(slug)
    return slug


def new_id(scan, *parts):
    return stable_id('monthly_load', scan, *parts)


# Roles

def new_role(org, title, source_url, primary, note=NOTE):
    category = classify_role_category(title)
    return {'concurrent': category == 'board', 'employment_type': '', 'is_current': True, 'month_from': '',
            # Existing roles carry the organisation's full name; `name` is an abbreviation (KLK, PNB).
            'move_type': '', 'notes': note, 'org_id': org['org_id'], 'organization': org.get('full_name') or org['name'],
            'primary_role': primary, 'role_category': '' if category == 'unspecified' else category,
            'role_subcategory': '', 'role_title': title, 'scope': '', 'sector_transition': '', 'seniority': '',
            'source': source_url, 'source_confidence': 1, 'status': 'active', 'tenure_display': '',
            'tenure_years': 0, 'year_from': '', 'year_from_precision': '', 'year_to': '', 'year_to_precision': ''}


def role_key(role):
    return (role.get('org_id') or diff.base_normalize(role.get('organization') or ''), diff.title_key(role.get('role_title')))


def person_flags(roles):
    current = [r for r in roles if r.get('is_current') is True and r.get('status') in diff.ACTIVE]
    cats = {r.get('role_category') for r in current}
    titles = ' '.join(diff.title_key(r.get('role_title')) for r in current)
    return {'is_board_member': 'board' in cats, 'is_csuite': 'executive' in cats,
            'is_chairman': 'chairman' in titles, 'is_ne_director': 'non executive' in titles}


# Plan

def read_db(path):
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    people = {}
    for row in db.execute('select * from people'):
        p = dict(row)
        p['roles'] = json.loads(p['roles'] or '[]')
        people[p['id']] = p
    orgs = [dict(r) for r in db.execute('select id, org_id, name, full_name from organisations')]
    history = [dict(r) for r in db.execute('select id, person, company, role_title, role_title_raw, appointment_status, '
                                            'revision, legacy_payload_json from person_history')]
    deletions = {r[0] for r in db.execute('select slug from deletions')}
    db.close()   # an open handle keeps the file locked on Windows
    return people, orgs, history, deletions


def verified(review, item_id):
    v = review['verdicts'].get(item_id)
    return v is not None and v['final'] == 'correct'


def build_plan(run_root, db_path, merge_groups, note=None, *, scan_date, scan_id=None):
    metadata = scan_metadata(scan_date, scan_id)
    scan = metadata['scan']
    note = note if note is not None else f'{NOTE}, monthly scan {scan_date}'
    run_root = Path(run_root)
    people, orgs, history, deletions = read_db(db_path)
    org_by_code = {o['org_id']: o for o in orgs}
    review = json.loads((run_root / 'review' / 'review_results.json').read_text(encoding='utf-8'))
    items = []
    for packet_path in sorted((run_root / 'review' / 'packets').glob('*.json')):
        packet = json.loads(packet_path.read_text(encoding='utf-8'))
        for it in packet['items']:
            items.append({**it, 'org_id': packet['org_id'], 'company': packet['company']})
    skipped = defaultdict(list)

    # Merges first: every later operation on a duplicate is redirected to its kept record.
    redirect, merges = {}, []
    for g in merge_groups:
        keep, dups = g['keep'], [d for d in g['duplicates'] if d != g['keep']]
        if keep not in people or any(d not in people for d in dups):
            skipped['merge_record_missing'].append(g['group'])
            continue
        merges.append({'group': g['group'], 'keep': keep, 'duplicates': dups})
        for d in dups:
            redirect[d] = keep

    def target(pid):
        return redirect.get(pid, pid)

    adds, titles, creates = defaultdict(list), [], defaultdict(list)
    for it in items:
        if not verified(review, it['item_id']):
            continue
        org = org_by_code.get(it['org_id'])
        if org is None:
            skipped['org_not_in_db'].append(it['item_id'])
            continue
        if it['bucket'] == 'new_person':
            creates[diff.person_key(it['name'])].append((it, org))
        elif it['bucket'] == 'new_appointment':
            adds[target(it['person_id'])].append((it, org))
        elif it['bucket'] == 'title_change':
            titles.append((it, org))

    ops = [{'op': 'merge', **m} for m in merges]
    taken = {p['slug'] for p in people.values()}
    for key, rows in sorted(creates.items()):
        if not key:
            skipped['empty_name'].extend(r[0]['item_id'] for r in rows)
            continue
        full_name, honorifics = split_name(rows[0][0]['name'])
        roles, seen = [], set()
        for n, (it, org) in enumerate(rows):
            role = new_role(org, it['title'], it['source_url'], primary=not roles, note=note)
            if role_key(role) not in seen:
                seen.add(role_key(role))
                roles.append(role)
        pid = new_id(scan, 'person', key)
        first = roles[0]
        record = {'id': pid, 'full_name': full_name, 'honorifics': honorifics, 'slug': make_slug(full_name, taken),
                  'roles': roles, 'current_primary_org': first['organization'], 'current_primary_org_id': first['org_id'],
                  'current_primary_role': first['role_title'], 'batch_source': scan, 'last_updated': scan_date,
                  'profiled_date': scan_date, **person_flags(roles)}
        ops.append({'op': 'create_person', 'record': record, 'items': [r[0]['item_id'] for r in rows],
                    'companies': sorted({r[1]['org_id'] for r in rows})})
    for pid, rows in sorted(adds.items()):
        person = people.get(pid)
        if person is None:
            skipped['person_missing'].extend(r[0]['item_id'] for r in rows)
            continue
        existing = {role_key(r) for r in person['roles'] if r.get('is_current') is True}
        new_roles = []
        for it, org in rows:
            role = new_role(org, it['title'], it['source_url'], primary=False, note=note)
            if role_key(role) in existing:
                skipped['role_already_current'].append(it['item_id'])
                continue
            existing.add(role_key(role))
            new_roles.append((it['item_id'], role))
        if new_roles:
            ops.append({'op': 'add_roles', 'person': pid, 'expected_updated': person['updated'],
                        'roles': [r for _, r in new_roles], 'items': [i for i, _ in new_roles]})
    for it, org in titles:
        pid = target(it['person_id'])
        person = people.get(pid)
        if person is None:
            skipped['person_missing'].append(it['item_id'])
            continue
        names = {org['name'], org.get('full_name'), it['company']}
        current = [i for i, r in enumerate(person['roles']) if r.get('is_current') is True and r.get('status') in diff.ACTIVE
                   and (r.get('org_id') == org['org_id'] or (not r.get('org_id') and diff.org_text_matches(r.get('organization'), names)))]
        if len(current) != 1:
            skipped['title_change_role_not_unique'].append(it['item_id'])
            continue
        index = current[0]
        ops.append({'op': 'change_title', 'person': pid, 'expected_updated': person['updated'], 'role_index': index,
                    'company': org['id'], 'before_role': dict(person['roles'][index]),
                    'old_title': person['roles'][index].get('role_title'), 'new_title': it['title'],
                    'source': it['source_url'], 'items': [it['item_id']]})
    orgs_by_code = defaultdict(list)
    for o in orgs:
        orgs_by_code[o['org_id']].append({'id': o['id'], 'org_id': o['org_id']})
    return {**metadata, 'built_at': datetime.now(timezone.utc).isoformat(), 'db_sha256': sha256_file(db_path),
            'ops': ops, 'skipped': {k: v for k, v in skipped.items()},
            'history_rows_by_person': {pid: [h['id'] for h in history if h['person'] == pid]
                                       for m in merges for pid in m['duplicates']},
            'history_title_rows': {f"{op['person']}#{op['role_index']}": [h['id'] for h in history if h['person'] == op['person']
                                   and h['company'] == op['company'] and h['appointment_status'] == 'current'
                                   and (h['role_title_raw'] or h['role_title']) == op['old_title']]
                                   for op in ops if op['op'] == 'change_title'},
            'orgs': dict(orgs_by_code), 'deleted_slugs_before': sorted(deletions)}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


# Apply

class Writer:
    """Superuser client for one load. Every write appends its prior state to the ledger."""

    def __init__(self, url, email, password, ledger):
        self.url, self.ledger = url.rstrip('/'), Path(ledger)
        r = requests.post(self.url + '/api/admins/auth-with-password', json={'identity': email, 'password': password}, timeout=30)
        r.raise_for_status()
        self.headers = {'Authorization': r.json()['token']}

    def call(self, method, path, body=None, ok=(200, 204)):
        for attempt in range(4):
            r = requests.request(method, self.url + path, headers=self.headers, json=body, timeout=60)
            if r.status_code in (429, 502, 503) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code not in ok:
                raise RuntimeError(f'{method} {path} -> {r.status_code}: {r.text[:300]}')
            return r.json() if r.text else {}

    def get(self, collection, rid):
        return self.call('GET', f'/api/collections/{collection}/records/{rid}')

    def exists(self, collection, rid):
        r = requests.get(f'{self.url}/api/collections/{collection}/records/{rid}', headers=self.headers, timeout=60)
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True

    def create_missing(self, collection, record, op):
        """Idempotent create: a rerun after an interrupted load skips records already written."""
        return self.create(collection, record, op)['outcome'] == 'applied'

    def log(self, entry):
        with self.ledger.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'at': datetime.now(timezone.utc).isoformat(), **entry}, ensure_ascii=False) + '\n')

    def update(self, collection, rid, fields, before, op):
        self.log({'op': op, 'collection': collection, 'id': rid, 'before': {k: before.get(k) for k in fields}, 'after': fields})
        return self.call('POST', '/api/talent/monthly-record', {
            'action': 'update', 'collection': collection, 'id': rid,
            'expected_revision': before.get('revision', 0), 'expected_updated': before['updated'],
            'before': {k: before.get(k) for k in fields}, 'fields': fields})

    def create(self, collection, record, op):
        if record.get('revision', 0) != 0:
            raise ValueError('new records must start at revision zero')
        self.log({'op': op, 'collection': collection, 'id': record['id'], 'before': None, 'after': record})
        return self.call('POST', '/api/talent/monthly-record', {
            'action': 'create', 'collection': collection, 'id': record['id'],
            'fields': {k: v for k, v in record.items() if k not in ('id', 'revision')}})


def history_for(person, roles, plan):
    metadata = validate_plan(plan)
    scan, scan_date = metadata['scan'], metadata['scan_date']
    rows = []
    orgs = plan['orgs']
    for role in roles:
        row = history_row(plan['db_sha256'], person, len(person['roles']) + len(rows), role, orgs)
        row['id'] = new_id(scan, 'history', person['id'], checksum(role))
        row['migration_key'] = f"{scan}:{row['id']}"
        row['verification_status'] = 'verified'
        row['first_observed_at'] = row['last_verified_at'] = scan_date + ' 00:00:00.000Z'
        row['legacy_payload_json'] = encoded(role)
        rows.append(row)
    return rows


def ensure_merged_into_field(w):
    """Add people.merged_into and hide merged records from the list and view rules."""
    col = w.call('GET', '/api/collections/people')
    fields = col['schema']
    if not any(f['name'] == 'merged_into' for f in fields):
        fields = fields + [{'system': False, 'name': 'merged_into', 'type': 'text', 'required': False,
                            'presentable': False, 'unique': False, 'options': {'min': None, 'max': None, 'pattern': ''}}]
    rule = '@request.auth.id != "" && merged_into = ""'
    patch = {'schema': fields, 'listRule': rule, 'viewRule': rule}
    w.log({'op': 'people_schema', 'collection': '_collections', 'id': 'people',
           'before': {'listRule': col['listRule'], 'viewRule': col['viewRule'], 'fields': [f['name'] for f in col['schema']]},
           'after': {'listRule': rule, 'viewRule': rule, 'added_field': 'merged_into'}})
    w.call('PATCH', '/api/collections/people', patch)


def title_after(role, op, scan_date):
    category = classify_role_category(op['new_title'])
    note = f"Title updated from '{op['old_title']}' per the official page, monthly scan {scan_date}"
    return {**role, 'role_title': op['new_title'], 'source': op['source'],
            'role_category': role.get('role_category', '') if category == 'unspecified' else category,
            'notes': '; '.join(filter(None, [role.get('notes'), note]))}


def ended_role(role, op, scan_date):
    year, month, precision = op['end']
    note = f"Ended: {op['reason']} ({op['source']}), {op.get('verified_as', 'verified in the monthly scan of ' + scan_date)}"
    return {**role, 'is_current': False, 'status': 'ended', 'primary_role': False,
            'year_to': year or '', 'year_to_precision': precision if year else '',
            **({'month_to': month} if month else {}),
            'notes': '; '.join(filter(None, [role.get('notes'), note]))}


def apply_plan(plan, w, only=None):
    metadata = validate_plan(plan)
    scan, scan_date = metadata['scan'], metadata['scan_date']
    counts = defaultdict(int)
    ops = [o for o in plan['ops'] if only is None or o['op'] in only]
    if any(o['op'] == 'merge' for o in ops):
        ensure_merged_into_field(w)
    for op in ops:
        kind = op['op']
        if kind == 'merge':
            tag = f"merge:{op['group']}"
            keep = w.get('people', op['keep'])
            dups = [w.get('people', d) for d in op['duplicates']]
            if all(dup.get('merged_into') == op['keep'] for dup in dups):
                counts['already_applied'] += 1  # the kept record was updated before any duplicate was marked
                continue
            # Kept record first, so an interrupted merge never leaves marked duplicates whose roles were not moved.
            roles = list(keep.get('roles') or [])
            have = {role_key(r) for r in roles}
            for dup in dups:
                for r in dup.get('roles') or []:
                    if role_key(r) not in have:
                        have.add(role_key(r))
                        roles.append({**r, 'primary_role': False})
            if len(roles) != len(keep.get('roles') or []):
                w.update('people', op['keep'], {'roles': roles, 'last_updated': scan_date, **person_flags(roles)}, keep, tag)
            for dup in dups:
                d = dup['id']
                for hid in plan['history_rows_by_person'].get(d, []):
                    h = w.get('person_history', hid)
                    if h.get('person') != op['keep']:
                        w.update('person_history', hid, {'person': op['keep']}, h, tag)
                w.create_missing('deletions', {'id': new_id(scan, 'deletion', d), 'slug': dup['slug'], 'deleted_at': scan_date,
                                               'deleted_by': scan, 'reason': f"merged into {keep['slug']} ({op['group']})"}, tag)
                if dup.get('merged_into') != op['keep']:
                    w.update('people', d, {'merged_into': op['keep']}, dup, tag)
        elif kind == 'create_person':
            rec = op['record']
            w.create_missing('people', rec, 'create_person')
            for row in history_for({**rec, 'roles': []}, rec['roles'], plan):
                w.create_missing('person_history', row, 'create_person')
        elif kind == 'add_roles':
            person = w.get('people', op['person'])
            if person['updated'] != op['expected_updated'] and not person.get('last_updated') == scan_date:
                w.log({'op': 'skip_changed', 'id': op['person'], 'items': op['items']})
                counts['skipped_changed'] += 1
                continue
            have = {role_key(r) for r in person.get('roles') or [] if r.get('is_current') is True}
            missing = [r for r in op['roles'] if role_key(r) not in have]
            if missing:
                roles = list(person.get('roles') or []) + missing
                w.update('people', op['person'], {'roles': roles, 'last_updated': scan_date, **person_flags(roles)}, person,
                         'add_roles')
            for row in history_for({**person, 'roles': []}, op['roles'], plan):
                w.create_missing('person_history', row, 'add_roles')
        elif kind == 'change_title':
            person = w.get('people', op['person'])
            roles = list(person.get('roles') or [])
            before = op.get('before_role')
            matches = [i for i, role in enumerate(roles) if before and role in (before, title_after(before, op, scan_date))]
            if len(matches) != 1:
                w.log({'op': 'skip_changed', 'id': op['person'], 'items': op['items']})
                counts['skipped_changed'] += 1
                continue
            i = matches[0]
            changed = False
            if roles[i] == before:
                was_primary = (person.get('current_primary_role') == roles[i].get('role_title')
                               and ((roles[i].get('org_id') and person.get('current_primary_org_id') == roles[i]['org_id'])
                                    or (roles[i].get('organization') and person.get('current_primary_org') == roles[i]['organization'])))
                roles[i] = title_after(before, op, scan_date)
                primary = {'current_primary_role': op['new_title']} if was_primary else primary_fields(person, roles)
                fields = {'roles': roles, 'last_updated': scan_date, **person_flags(roles), **primary}
                w.update('people', op['person'], fields, person, 'change_title')
                changed = True
            # A prior attempt may have committed the person but failed on history.
            # Complete each outstanding write before declaring the operation applied.
            for hid in plan['history_title_rows'].get(f"{op['person']}#{op['role_index']}", []):
                h = w.get('person_history', hid)
                company_ids = {o['id'] for o in plan['orgs'].get(roles[i].get('org_id'), [])}
                if op.get('company'):
                    company_ids = {op['company']}
                if h.get('person') != op['person'] or h.get('company') not in company_ids or h.get('appointment_status') != 'current':
                    continue
                if h.get('role_title') == op['new_title'] and h.get('role_title_raw') == op['new_title']:
                    continue
                if (h.get('role_title_raw') or h.get('role_title')) != op['old_title']:
                    continue
                w.update('person_history', hid, {'role_title': op['new_title'], 'role_title_raw': op['new_title'],
                                                 'last_verified_at': scan_date + ' 00:00:00.000Z'}, h, 'change_title')
                changed = True
            if not changed:
                counts['already_applied'] += 1
                continue
        elif kind == 'end_role':
            person = w.get('people', op['person'])
            roles = list(person.get('roles') or [])
            before_roles = op.get('before_roles') or []
            matches = [[i for i, role in enumerate(roles) if role in (before, ended_role(before, op, scan_date))]
                       for before in before_roles]
            targets = [m[0] for m in matches if len(m) == 1]
            if not matches or len(targets) != len(matches) or len(set(targets)) != len(targets):
                w.log({'op': 'skip_changed', 'id': op['person'], 'items': op['items']})
                counts['skipped_changed'] += 1
                continue
            changed = False
            open_now = [i for i in targets if roles[i].get('is_current') is True]
            year, month, precision = op['end']
            for i in open_now:
                roles[i] = ended_role(roles[i], op, scan_date)
            if open_now:
                fields = {'roles': roles, 'last_updated': scan_date, **person_flags(roles), **primary_fields(person, roles)}
                w.update('people', op['person'], fields, person, 'end_role')
                changed = True
            for hid in op['history_ids']:
                h = w.get('person_history', hid)
                if h.get('appointment_status') != 'ended':
                    w.update('person_history', hid, {'appointment_status': 'ended', 'end_year': year or 0, 'end_month': month or 0,
                                                     'end_day': 0, 'end_precision': precision if year else 'unknown',
                                                     'verification_status': 'verified',
                                                     'last_verified_at': scan_date + ' 00:00:00.000Z'}, h, 'end_role')
                    changed = True
            if not changed:
                counts['already_applied'] += 1
                continue
        counts[kind] += 1
    return dict(counts)


def primary_fields(person, roles):
    """Keep current_primary_* pointing at a role that is still current."""
    current = [r for r in roles if r.get('is_current') is True and r.get('status') in diff.ACTIVE]
    if any(r.get('org_id') == person.get('current_primary_org_id') and r.get('role_title') == person.get('current_primary_role')
           for r in current):
        return {}
    best = next((r for r in current if r.get('primary_role') is True), current[0] if current else None)
    if best is None:
        return {'current_primary_org': '', 'current_primary_org_id': '', 'current_primary_role': ''}
    return {'current_primary_org': best.get('organization', ''), 'current_primary_org_id': best.get('org_id', ''),
            'current_primary_role': best.get('role_title', '')}


def parse_end(value):
    m = re.match(r'^\s*(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?', str(value or ''))
    if not m:
        return (0, 0, 'unknown')
    year, month = int(m.group(1)), int(m.group(2) or 0)
    return (year, month, 'month' if month else 'year')


def build_removal_plan(pending_path, evidence, db_path, *, scan_date, scan_id=None):
    """end_role ops for departures the evidence check confirmed; merged people resolve to their kept record."""
    metadata = scan_metadata(scan_date, scan_id)
    people, orgs, history, _ = read_db(db_path)
    org_pb = {o['org_id']: o['id'] for o in orgs}
    pending = {p['item_id']: p for p in json.loads(Path(pending_path).read_text(encoding='utf-8'))}
    ops, skipped = [], defaultdict(list)
    for ev in evidence:
        item = pending.get(ev['item_id'])
        if item is None or ev.get('status') != 'departed' or not ev.get('confirmed'):
            continue
        pid = item['person_id']
        while people.get(pid, {}).get('merged_into'):
            pid = people[pid]['merged_into']
        person = people.get(pid)
        if person is None:
            skipped['person_missing'].append(ev['item_id'])
            continue
        indexes = [i for i, r in enumerate(person['roles']) if r.get('is_current') is True and r.get('org_id') == item['org_id']
                   and diff.title_key(r.get('role_title')) == diff.title_key(item['title'])]
        if not indexes:
            skipped['no_current_role'].append(ev['item_id'])
            continue
        company = org_pb.get(item['org_id'])
        hist = [h['id'] for h in history if h['person'] == pid and h['company'] == company and h['appointment_status'] == 'current'
                and diff.title_key(h['role_title'] or h['role_title_raw']) == diff.title_key(item['title'])]
        ops.append({'op': 'end_role', 'person': pid, 'org_id': item['org_id'], 'role_title': item['title'],
                    'role_indexes': indexes, 'before_roles': [dict(person['roles'][i]) for i in indexes], 'history_ids': hist, 'end': parse_end(ev.get('departure_date')),
                    'reason': (ev.get('note') or 'departed')[:200], 'source': ev.get('source_url', ''), 'items': [ev['item_id']],
                    **({'verified_as': ev['verified_as']} if ev.get('verified_as') else {})})
    return {**metadata, 'built_at': datetime.now(timezone.utc).isoformat(), 'db_sha256': sha256_file(db_path),
            'ops': ops, 'skipped': dict(skipped), 'orgs': {}, 'history_rows_by_person': {}, 'history_title_rows': {}}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m talent_ingest.monthly_load')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--run', required=True)
    p.add_argument('--db', required=True, help='a copy of the target data.db, taken just before planning')
    p.add_argument('--merges', required=True, help='JSON list of {group, keep, duplicates}')
    p.add_argument('--note', default=None, help='note recorded on every role this load adds')
    p.add_argument('--out', required=True)
    r = sub.add_parser('plan-removals')
    r.add_argument('--pending', required=True)
    r.add_argument('--evidence', required=True, help='JSON list of {item_id, status, confirmed, departure_date, source_url, note}')
    r.add_argument('--db', required=True)
    r.add_argument('--out', required=True)
    for planner in (p, r):
        planner.add_argument('--scan-date', required=True, help='reviewed capture date, YYYY-MM-DD')
        planner.add_argument('--scan-id', help='stable run identifier; defaults to monthly_scan_YYYYMMDD')
    a = sub.add_parser('apply')
    a.add_argument('--plan', required=True)
    a.add_argument('--pb', required=True)
    a.add_argument('--env', required=True, help='.env holding PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD')
    a.add_argument('--ledger', required=True)
    a.add_argument('--only', nargs='*')
    args = parser.parse_args(argv)
    if args.command in ('plan', 'plan-removals'):
        plan = (build_plan(args.run, args.db, json.loads(Path(args.merges).read_text(encoding='utf-8')), args.note, scan_date=args.scan_date, scan_id=args.scan_id) if args.command == 'plan'
                else build_removal_plan(args.pending, json.loads(Path(args.evidence).read_text(encoding='utf-8')), args.db, scan_date=args.scan_date, scan_id=args.scan_id))
        Path(args.out).write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
        kinds = defaultdict(int)
        for o in plan['ops']:
            kinds[o['op']] += 1
        print(json.dumps({'ops': kinds, 'skipped': {k: len(v) for k, v in plan['skipped'].items()}}))
    else:
        from dotenv import dotenv_values
        plan = json.loads(Path(args.plan).read_text(encoding='utf-8'))
        validate_plan(plan)
        env = dotenv_values(args.env)
        w = Writer(args.pb, env['PB_ADMIN_EMAIL'], env['PB_ADMIN_PASSWORD'], args.ledger)
        print(json.dumps(apply_plan(plan, w, set(args.only) if args.only else None)))


if __name__ == '__main__':
    main()
