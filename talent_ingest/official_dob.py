"""Reviewed official DOB facts: complete dates, bound Jev receipts and atomic CAS writes.

Source authority and identity are human review decisions, retained in the scored fact.
Capture the source and its SHA-256 before scoring; never infer a birth date from age.
"""
import re
from datetime import date
from urllib.parse import urlsplit

from .jev import hold_reason

MONTHS = (
    ('january', 'januari'), ('february', 'februari'), ('march', 'mac'), ('april',),
    ('may', 'mei'), ('june', 'jun'), ('july', 'julai'), ('august', 'ogos'),
    ('september',), ('october', 'oktober'), ('november',), ('december', 'disember'))


def explicit_date(value, quote):
    """Require a full calendar date following a birth cue in the same sentence.

    Ambiguous numeric dates and inferred ages deliberately require further review.
    """
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return False
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    if not date(1800, 1, 1) <= parsed <= date.today():
        return False
    month = '(?:' + '|'.join(MONTHS[parsed.month - 1]) + ')'
    day, year = parsed.day, parsed.year
    suffix = 'th' if 11 <= day <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
    printed_day = rf'0?{day}(?:{suffix})?'
    printed = rf'(?:{printed_day}\s+{month}\s+{year}|{month}\s+{printed_day},?\s+{year}|{value})'
    cue = r'\b(?:born|dilahirkan|tarikh lahir|date of birth)\b'
    return bool(re.search(cue + r'[^.!?\n]{0,100}?' + r'(?<!\w)' + printed + r'(?!\w)',
                          str(quote), re.I))


def fields_for(live, person, fact):
    """Fail closed on source, identity, score or existing-data conflicts."""
    if live.get('id') != person.get('person_id') or live.get('full_name') != person.get('full_name'):
        raise ValueError('identity_changed')
    if live.get('is_manually_edited') or live.get('merged_into'):
        raise ValueError('protected_identity')
    if fact.get('conflicts') or not fact.get('identity_review') or not fact.get('official_source_review'):
        raise ValueError('source_or_identity_review_required')
    if (urlsplit(str(fact.get('source_url', ''))).scheme != 'https'
            or not re.fullmatch(r'[a-f0-9]{64}', str(fact.get('source_sha256', '')))):
        raise ValueError('source_capture_required')
    if not explicit_date(fact.get('value'), fact.get('quote')):
        raise ValueError('explicit_complete_birth_date_required')
    reason = hold_reason(person, 'date_of_birth', fact)
    if reason:
        raise ValueError(reason)
    if fact['quote'] not in fact['verification']['source_text']:
        raise ValueError('quote_missing_from_scored_source')
    existing = live.get('date_of_birth')
    if existing == fact['value']:
        return {}
    if existing:
        raise ValueError('existing_birth_date_conflict')
    return {'date_of_birth': fact['value'],
            'date_of_birth_evidence': {'person': person, 'fact': fact}}


def ensure_fields(writer):
    """Add optional date-only text and evidence JSON without replacing existing schema."""
    collection = writer.call('GET', '/api/collections/people')
    schema = collection['schema']
    wanted = {'date_of_birth': 'text', 'date_of_birth_evidence': 'json'}
    for field in schema:
        if field['name'] in wanted and field['type'] != wanted[field['name']]:
            raise ValueError('incompatible_existing_dob_schema')
    names = {field['name'] for field in schema}
    added = [{'name': name, 'type': kind, 'system': False, 'required': False,
              'presentable': False, 'unique': False,
              'options': {'maxSize': 100000} if kind == 'json' else
              {'min': None, 'max': 10, 'pattern': r'^\d{4}-\d{2}-\d{2}$'}}
             for name, kind in wanted.items() if name not in names]
    if added:
        writer.log({'op': 'dob_schema', 'before': schema, 'added': added})
        writer.call('PATCH', '/api/collections/people', {'schema': schema + added})


def apply(writer, person, fact):
    live = writer.get('people', person['person_id'])
    fields = fields_for(live, person, fact)
    if not fields:
        return {'outcome': 'already_applied'}
    return writer.update('people', live['id'], fields, live, 'official_date_of_birth')
