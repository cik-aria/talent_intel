"""Load signed-off background research into PocketBase: plan, then apply with a ledger.

Input is the decisions file exported from the sign-off page. Every fact must carry a
matching source-verification and passing Jev receipt. Legacy approvals and changed facts
are held; apply rejects old or altered plans before any write. What is loaded, per person:

  gender, nationality, estimated_age, education_summary, key_qualifications
                       written only when the field is empty (or holds a "not disclosed"
                       placeholder). Existing values are never overwritten.
  date_of_appointment  sets the start year/month of the person's one current role, only
                       when the person has exactly one and it has no start year.
  career_history       added as ended past roles, deduplicated against the roles already
                       held. A role at an organisation where the person currently holds a
                       role is skipped (it is the current role), as are vague entries
                       ("Various positions") and unnamed organisations.

Ambiguous identities are excluded unless asked for. Nothing is deleted. Every write
records the prior state in the ledger; a rerun after an interruption writes nothing twice.

    python -m talent_ingest.enrichment_load plan  --decisions <signoff-decisions.json> --db <data.db copy> --out <plan.json>
    python -m talent_ingest.enrichment_load apply --plan <plan.json> --pb http://127.0.0.1:8095 --env <.env> --ledger <ledger.jsonl>
"""
import argparse
import csv
import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from .general_reader import diff
from .local_verification import classify_role_category
from .migration import encoded, history_row, stable_id
from .monthly_load import Writer, read_db, role_key, sha256_file
from .pocketbase import checksum
from .jev import hold_reason, digest, POLICY as JEV_POLICY

SCAN = 'enrichment_202610'
CURRENT_YEAR = date.today().year
PLACEHOLDER = re.compile(r'^\s*(not (disclosed|available|stated|specified)|n/?a|unknown|none|-)\b', re.I)
# Not a role title: a placeholder, a note about the entry, or several roles run together.
VAGUE_TITLE = re.compile(r'^\s*(various|several|multiple|other|leadership positions|joined|rejoined|\(|responsible for)'
                         r'|as printed|last position|;|\bvarious\b', re.I)
ROLE_WORD = re.compile(r'officer|director|manager|chair|president|partner|engineer|secretary|head\b|executive|advis|consultant|'
                       r'accountant|architect|economist|analyst|lawyer|advocate|auditor|actuary|governor|minister|member|'
                       r'\bceo\b|\bcfo\b|\bcoo\b|founder|owner|trustee|controller|principal|associate|assistant|'
                       r'clerk|trainee|pupil|lecturer|professor|dean|judge|commissioner|ambassador|representative|liaison|'
                       r'physician|cardiologist|specialist|surgeon|valuer|technician|supervisor|leader|lead\b|banker|'
                       r'trader|broker|counsel|solicitor|registrar|treasurer|coordinator|administrator|inspector', re.I)
UNNAMED_ORG = re.compile(r'unnamed|not (named|stated|specified)|\bunknown\b', re.I)
FIELD_ORDER = ('gender', 'nationality', 'estimated_age', 'education_summary', 'key_qualifications')


def new_id(*parts):
    return stable_id('enrichment_load', SCAN, *parts)


def is_empty(value):
    if value in (None, '', 0, []):
        return True
    return isinstance(value, str) and bool(PLACEHOLDER.match(value))


MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october',
          'november', 'december']


def year_of(value):
    """A four-digit year from 2020-03-31, FY2025, "31 March 2020" and similar."""
    m = re.search(r'(?<!\d)((?:19|20)\d{2})(?!\d)', str(value or ''))
    return int(m.group(1)) if m and 1980 <= int(m.group(1)) <= CURRENT_YEAR else None


def parse_date(value):
    """(year, month, day) from 2020-11-19, 19 November 2020, November 2020 or 2020; zeros for parts not given."""
    text = str(value or '').strip()
    iso = re.match(r'^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?$', text)
    if iso:
        return int(iso.group(1)), int(iso.group(2) or 0), int(iso.group(3) or 0)
    year = year_of(text)
    if not year:
        return None
    month = next((i + 1 for i, name in enumerate(MONTHS) if re.search(rf'\b{name[:3]}[a-z]*\b', text.lower())), 0)
    day = re.search(r'(?<!\d)(\d{1,2})(?!\d)(?:st|nd|rd|th)?\s+(?:of\s+)?[A-Za-z]{3}', text)
    return year, month, int(day.group(1)) if day and month and 1 <= int(day.group(1)) <= 31 else 0


def age_now(fact):
    """The printed age brought forward to this year, from the date it applies to (as-at date,
    else the source's date, else the research date, which is this year)."""
    base = year_of(fact.get('as_of')) or year_of(fact.get('source_date')) or CURRENT_YEAR
    try:
        printed = int(fact['value'])
    except (KeyError, TypeError, ValueError):
        return None
    age = printed + (CURRENT_YEAR - base)
    return (age, base) if 18 <= age <= 100 else None


def chosen(values):
    """One value, or None when the approved facts disagree."""
    unique = list(dict.fromkeys(values))
    return unique[0] if len(unique) == 1 else None


def nationality_case(text):
    """'new zealander' -> 'New Zealander', 'sri lankan/british' -> 'Sri Lankan/British'; keeps 'and'/'of' lower case."""
    out = re.sub(r"[A-Za-z']+", lambda m: m.group(0) if m.group(0).lower() in ('and', 'of') else m.group(0)[:1].upper() + m.group(0)[1:].lower(),
                 text.strip())
    return re.sub(r"\bPr\b", "PR", out)


def person_fields(facts):
    """Scalar people fields from a person's approved facts, and the facts each came from."""
    by = defaultdict(list)
    for f in facts:
        by[f['field']].append(f)
    fields, used, conflicts = {}, defaultdict(list), []
    if by['gender']:
        values = [str(f['value']).strip().capitalize() for f in by['gender'] if str(f.get('value', '')).strip().lower() in ('male', 'female')]
        value = chosen(values)
        if value:
            fields['gender'] = value
            used['gender'] = by['gender']
        elif values:
            conflicts.append('gender')
    if by['nationality']:
        value = chosen([nationality_case(str(f['value'])) for f in by['nationality'] if str(f.get('value', '')).strip()])
        if value:
            fields['nationality'] = value
            used['nationality'] = by['nationality']
        else:
            conflicts.append('nationality')
    ages = [(age_now(f), f) for f in by['age']]
    ages = [(a, f) for a, f in ages if a]
    if ages:
        (age, base), fact = max(ages, key=lambda x: x[0][1])   # the most recent source
        fields['estimated_age'] = age
        # estimated_age is the printed age brought forward to CURRENT_YEAR; keep the printed figure, the year it
        # was printed for, and the year the stored age is valid for, so it can be brought forward again later.
        fields.update({'age_printed': int(fact['value']), 'age_source_year': base, 'age_valid_year': CURRENT_YEAR})
        used['estimated_age'] = [{**fact, 'printed': fact['value'], 'as_of_year_used': base}]
    for field, key in (('education', 'education_summary'), ('qualifications', 'key_qualifications')):
        values = list(dict.fromkeys(str(f['value']).strip() for f in by[field] if str(f.get('value', '')).strip()))
        if values:
            fields[key] = '; '.join(values)
            used[key] = by[field]
    return fields, dict(used), conflicts


def resolve_org(text, orgs):
    """The one organisation record this text names, else None."""
    hits = [o for o in orgs if diff.org_text_matches(text, {n for n in (o['name'], o.get('full_name')) if n})]
    return hits[0] if len(hits) == 1 else None


def past_role(fact, org, note):
    title = ' '.join(str(fact.get('role_title') or '').split())
    category = classify_role_category(title)
    y_from, y_to = fact.get('year_from'), fact.get('year_to')
    return {'concurrent': False, 'employment_type': '', 'is_current': False, 'month_from': '', 'move_type': '',
            'notes': note, 'org_id': org['org_id'] if org else '',
            'organization': (org.get('full_name') or org['name']) if org else ' '.join(str(fact.get('organization') or '').split()),
            'primary_role': False, 'role_category': '' if category == 'unspecified' else category,
            'role_subcategory': '', 'role_title': title, 'scope': '', 'sector_transition': '', 'seniority': '',
            'source': fact.get('source_url', ''), 'source_confidence': 1, 'status': 'ended', 'tenure_display': '',
            'tenure_years': 0, 'year_from': y_from if isinstance(y_from, int) else '',
            'year_from_precision': 'year' if isinstance(y_from, int) else '',
            'year_to': y_to if isinstance(y_to, int) else '', 'year_to_precision': 'year' if isinstance(y_to, int) else ''}


def plan_past_roles(person, facts, orgs, skipped, label):
    have = {role_key(r) for r in person['roles']}
    current = [r for r in person['roles'] if r.get('is_current') is True]
    roles = []
    for f in facts:
        title, org_text = str(f.get('role_title') or '').strip(), str(f.get('organization') or '').strip()
        if not title or not org_text or VAGUE_TITLE.search(title) or (len(title.split()) < 3 and not ROLE_WORD.search(title)):
            skipped['career_vague_or_incomplete'].append(f'{label}: {title} | {org_text}')
            continue
        if ';' in org_text or UNNAMED_ORG.search(org_text):
            skipped['career_unnamed_organisation'].append(f'{label}: {title} | {org_text}')
            continue
        org = resolve_org(org_text, orgs)
        same_org_current = any((org and r.get('org_id') == org['org_id']) or
                               diff.org_text_matches(r.get('organization'), {org_text}) for r in current)
        if same_org_current and not isinstance(f.get('year_to'), int):
            skipped['career_is_current_role'].append(f'{label}: {title} | {org_text}')
            continue
        if isinstance(f.get('year_from'), int) and not isinstance(f.get('year_to'), int):
            # Started in a known year with no end printed: it may still be held, so it is not called ended.
            skipped['career_open_ended'].append(f"{label}: {title} | {org_text} ({f['year_from']}-?)")
            continue
        role = past_role(f, org, f"Background research, Oct 2026: {f.get('source_url', '')}")
        if role_key(role) in have:
            skipped['career_already_held'].append(f'{label}: {title} | {org_text}')
            continue
        have.add(role_key(role))
        roles.append(role)
    return roles


def start_date(person, facts, history, skipped, label):
    """Start of the person's single current role from the appointment date, or None."""
    parsed = [parse_date(f.get('value')) for f in facts]
    for f, p in zip(facts, parsed):
        if p is None:
            skipped['appointment_date_unreadable'].append(f"{label}: {f.get('value')}")
    value = chosen([p for p in parsed if p])
    if not value:
        return None
    current = [i for i, r in enumerate(person['roles']) if r.get('is_current') is True]
    if len(current) != 1:
        skipped['appointment_role_not_unique'].append(f'{label}: {value} ({len(current)} current roles)')
        return None
    i = current[0]
    if person['roles'][i].get('year_from') not in ('', None, 0):
        skipped['appointment_start_already_set'].append(f'{label}: {value}')
        return None
    y, m, d = value
    title = person['roles'][i].get('role_title')
    return {'role_index': i, 'year': y, 'month': m, 'day': d, 'precision': 'day' if d else 'month' if m else 'year',
            'history_ids': [h['id'] for h in history if h['person'] == person['id'] and h['appointment_status'] == 'current'
                            and (h['role_title_raw'] or h['role_title']) == title]}


def build_plan(decisions_path, db_path, include_ambiguous=False, scan_date=None):
    decisions = json.loads(Path(decisions_path).read_text(encoding='utf-8'))
    people, orgs, history, _deletions = read_db(db_path)
    scan_date = scan_date or date.today().isoformat()
    ops, skipped, held = [], defaultdict(list), []
    for entry in decisions['people']:
        pid, label = entry['person_id'], entry.get('full_name') or entry['person_id']
        person = people.get(pid)
        if person is None:
            skipped['person_missing'].append(label)
            continue
        if person.get('merged_into'):
            skipped['person_merged'].append(label)
            continue
        if entry.get('status') == 'ambiguous' and not include_ambiguous:
            skipped['identity_ambiguous'].append(label)
            continue
        facts = []
        for fact in entry['approved_facts']:
            reason = hold_reason(entry, fact.get('field'), fact)
            if reason:
                held.append({'person_id': pid, 'full_name': label, 'field': fact.get('field'),
                             'fact': fact, 'reason': reason})
                skipped[reason].append(f"{label}: {fact.get('field')}")
            else:
                facts.append(fact)
        fields, used, conflicts = person_fields(facts)
        skipped['conflicting_facts'] += [f'{label}: {c}' for c in conflicts]
        new_fields = {k: v for k, v in fields.items() if is_empty(person.get(k))}
        for k in fields.keys() - new_fields.keys():
            skipped['field_already_set'].append(f'{label}: {k}')
        start = start_date(person, [f for f in facts if f['field'] == 'date_of_appointment'], history, skipped, label)
        past = plan_past_roles(person, [f for f in facts if f['field'] == 'career_history'], orgs, skipped, label)
        if not (new_fields or start or past):
            continue
        ops.append({'op': 'enrich_person', 'person': pid, 'name': label, 'expected_updated': person['updated'],
                    'fields': {k: new_fields[k] for k in FIELD_ORDER if k in new_fields},
                    'before': {k: person.get(k) for k in new_fields},
                    'field_facts': {k: used[k] for k in new_fields if k in used},
                    'start': start, 'past_roles': past})
        op = ops[-1]
        op['jev_gate'] = {'policy': JEV_POLICY, 'operation_sha256': digest(op),
                          'person': {k: entry.get(k) for k in ('person_id', 'full_name', 'org_id', 'stock_code', 'company')},
                          'facts': facts}
    by_code = defaultdict(list)
    for o in orgs:
        by_code[o['org_id']].append({'id': o['id'], 'org_id': o['org_id']})
    return {'scan': SCAN, 'scan_date': scan_date, 'built_at': datetime.now(timezone.utc).isoformat(),
            'decisions_sha256': sha256_file(decisions_path), 'db_sha256': sha256_file(db_path),
            'ops': ops, 'skipped': dict(skipped), 'held': held, 'orgs': dict(by_code)}


def history_for(person, roles, plan):
    rows = []
    for role in roles:
        row = history_row(plan['db_sha256'], person, len(person['roles']) + len(rows), role, plan['orgs'])
        row['id'] = new_id('history', person['id'], checksum(role))
        row['migration_key'] = f"{SCAN}:{row['id']}"
        row['verification_status'] = 'verified'
        row['first_observed_at'] = row['last_verified_at'] = plan['scan_date'] + ' 00:00:00.000Z'
        row['legacy_payload_json'] = encoded(role)
        rows.append(row)
    return rows


AGE_PROVENANCE = ('age_printed', 'age_source_year', 'age_valid_year')


def ensure_age_fields(w):
    """Add the three numeric age-provenance fields to people if they are missing. Only the schema is sent."""
    col = w.call('GET', '/api/collections/people')
    have = {f['name'] for f in col['schema']}
    missing = [n for n in AGE_PROVENANCE if n not in have]
    if not missing:
        return
    fields = col['schema'] + [{'system': False, 'name': n, 'type': 'number', 'required': False, 'presentable': False,
                               'unique': False, 'options': {'min': None, 'max': None, 'noDecimal': True}} for n in missing]
    w.log({'op': 'people_schema', 'collection': '_collections', 'id': 'people', 'before': {'fields': sorted(have)},
           'after': {'added_fields': missing}})
    w.call('PATCH', '/api/collections/people', {'schema': fields})


def apply_plan(plan, w):
    # Validate every operation before any schema change, read, or canonical write.
    for op in plan['ops']:
        gate = op.get('jev_gate') or {}
        if (gate.get('policy') != JEV_POLICY or not gate.get('facts')
                or gate.get('operation_sha256') != digest({k: v for k, v in op.items() if k != 'jev_gate'})
                or gate.get('person', {}).get('person_id') != op.get('person')
                or any(hold_reason(gate['person'], f.get('field'), f) for f in gate['facts'])):
            raise ValueError('Jev verification missing, flagged, or stale; regenerate the enrichment plan')
    counts = defaultdict(int)
    if any('age_valid_year' in op['fields'] for op in plan['ops']):
        ensure_age_fields(w)
    for op in plan['ops']:
        person = w.get('people', op['person'])
        if person['updated'] != op['expected_updated'] and person.get('last_updated') != plan['scan_date']:
            w.log({'op': 'skip_changed', 'id': op['person'], 'name': op['name']})
            counts['skipped_changed'] += 1
            continue
        roles, changed = list(person.get('roles') or []), False
        write = {k: v for k, v in op['fields'].items() if is_empty(person.get(k))}
        if 'estimated_age' not in write:
            write = {k: v for k, v in write.items() if k not in AGE_PROVENANCE}
        start = op.get('start')
        if start and start['role_index'] < len(roles) and roles[start['role_index']].get('year_from') in ('', None, 0):
            roles[start['role_index']] = {**roles[start['role_index']], 'year_from': start['year'],
                                          'year_from_precision': start['precision'],
                                          **({'month_from': f"{start['month']:02d}"} if start['month'] else {})}
            changed = True
        have = {role_key(r) for r in roles}
        added = [r for r in op['past_roles'] if role_key(r) not in have]
        if added:
            roles += added
            changed = True
        if write or changed:
            w.log({'op': 'enrich_facts', 'id': op['person'], 'name': op['name'], 'facts': op['field_facts']})
            fields = {**write, 'last_updated': plan['scan_date']}
            if changed:
                fields['roles'] = roles
            w.update('people', op['person'], fields, person, 'enrich_person')
            counts['people_updated'] += 1
        else:
            counts['already_applied'] += 1
        for row in history_for({**person, 'roles': []}, op['past_roles'], plan):
            if w.create_missing('person_history', row, 'enrich_person'):
                counts['history_rows_created'] += 1
        if start:
            for hid in start['history_ids']:
                h = w.get('person_history', hid)
                if not h.get('start_year'):
                    w.update('person_history', hid, {'start_year': start['year'], 'start_month': start['month'],
                                                     'start_day': start['day'], 'start_precision': start['precision'],
                                                     'last_verified_at': plan['scan_date'] + ' 00:00:00.000Z'}, h, 'enrich_person')
                    counts['history_starts_set'] += 1
    return dict(counts)


def review_rows(plan):
    """One row per change, for a last look before applying."""
    for op in plan['ops']:
        for field, value in op['fields'].items():
            yield (op['name'], field, op['before'].get(field), value)
        if op['start']:
            s = op['start']
            yield (op['name'], 'current role start', '', f"{s['year']}-{s['month']:02d}-{s['day']:02d}")
        for r in op['past_roles']:
            yield (op['name'], 'past role added', '', f"{r['role_title']} · {r['organization']} ({r['year_from'] or '?'}–{r['year_to'] or '?'})")


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m talent_ingest.enrichment_load')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--decisions', required=True)
    p.add_argument('--db', required=True, help='a copy of the target data.db, taken just before planning')
    p.add_argument('--include-ambiguous', action='store_true')
    p.add_argument('--out', required=True)
    a = sub.add_parser('apply')
    a.add_argument('--plan', required=True)
    a.add_argument('--pb', required=True)
    a.add_argument('--env', required=True, help='.env holding PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD')
    a.add_argument('--ledger', required=True)
    args = parser.parse_args(argv)
    if args.command == 'plan':
        plan = build_plan(args.decisions, args.db, args.include_ambiguous)
        out = Path(args.out)
        out.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
        with open(out.with_suffix('.review.csv'), 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f)
            writer.writerow(['person', 'change', 'current value', 'new value'])
            writer.writerows(review_rows(plan))
        kinds = defaultdict(int)
        for op in plan['ops']:
            for k in op['fields']:
                kinds[k] += 1
            kinds['start_dates'] += bool(op['start'])
            kinds['past_roles'] += len(op['past_roles'])
        print(json.dumps({'people': len(plan['ops']), 'changes': dict(kinds), 'skipped': {k: len(v) for k, v in plan['skipped'].items()}}))
    else:
        from dotenv import dotenv_values
        env = dotenv_values(args.env)
        w = Writer(args.pb, env['PB_ADMIN_EMAIL'], env['PB_ADMIN_PASSWORD'], args.ledger)
        print(json.dumps(apply_plan(json.loads(Path(args.plan).read_text(encoding='utf-8')), w)))


if __name__ == '__main__':
    main()
