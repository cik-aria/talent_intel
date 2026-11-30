import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest import enrichment_load as el
from jev_fixtures import evaluator


def fact(field, value=None, **kw):
    return {'field': field, 'value': value, 'source_url': 'https://example.my/ar.pdf', 'quote': 'q', **kw}


def career(title, org, y_from=None, y_to=None):
    return {'field': 'career_history', 'role_title': title, 'organization': org, 'year_from': y_from, 'year_to': y_to,
            'source_url': 'https://example.my/ar.pdf', 'quote': 'q'}


class FieldTests(unittest.TestCase):
    def setUp(self):
        self._year = el.CURRENT_YEAR
        el.CURRENT_YEAR = 2026

    def tearDown(self):
        el.CURRENT_YEAR = self._year

    def test_age_is_brought_forward_from_the_date_it_applies_to(self):
        self.assertEqual((70, 2020), el.age_now({'value': 64, 'as_of': '2020-03-31'}))
        self.assertEqual((70, 2020), el.age_now({'value': 64, 'source_date': '2020-12-31'}))   # no as-at date: the source's
        self.assertEqual((58, 2026), el.age_now({'value': 58}))                                 # undated page: this year
        self.assertIsNone(el.age_now({'value': 14}))
        self.assertIsNone(el.age_now({'value': 'n/a'}))

    def test_most_recent_source_wins_for_age(self):
        fields, used, _ = el.person_fields([fact('age', 60, as_of='2020-06-30'), fact('age', 64, as_of='2024-06-30')])
        self.assertEqual(66, fields['estimated_age'])
        self.assertEqual(64, used['estimated_age'][0]['printed'])

    def test_conflicting_gender_is_not_loaded(self):
        fields, _, conflicts = el.person_fields([fact('gender', 'male'), fact('gender', 'female')])
        self.assertNotIn('gender', fields)
        self.assertEqual(['gender'], conflicts)

    def test_education_and_qualifications_are_joined_without_repeats(self):
        fields, _, _ = el.person_fields([fact('education', 'BA, UM'), fact('education', 'MBA, UKM'), fact('education', 'BA, UM'),
                                         fact('qualifications', 'FCCA')])
        self.assertEqual('BA, UM; MBA, UKM', fields['education_summary'])
        self.assertEqual('FCCA', fields['key_qualifications'])

    def test_placeholders_count_as_empty_real_values_do_not(self):
        for empty in ('', None, 0, 'Not disclosed in available sources', 'N/A'):
            self.assertTrue(el.is_empty(empty), empty)
        for kept in ('Malaysian', 'BA, UM', 61):
            self.assertFalse(el.is_empty(kept), kept)


class DateTests(unittest.TestCase):
    def setUp(self):
        self._year = el.CURRENT_YEAR
        el.CURRENT_YEAR = 2026

    def tearDown(self):
        el.CURRENT_YEAR = self._year

    def test_dates_in_words_and_iso_are_read(self):
        self.assertEqual((2020, 11, 19), el.parse_date('19 November 2020'))
        self.assertEqual((2023, 1, 0), el.parse_date('January 2023'))
        self.assertEqual((2024, 0, 0), el.parse_date('2024'))
        self.assertEqual((2021, 6, 15), el.parse_date('2021-06-15'))
        self.assertEqual((2022, 3, 1), el.parse_date('1st of March 2022'))
        self.assertIsNone(el.parse_date('since the early days'))

    def test_a_year_is_found_in_fiscal_year_labels(self):
        self.assertEqual(2025, el.year_of('FY2025'))
        self.assertEqual(2020, el.year_of('2020-12-31'))
        self.assertIsNone(el.year_of('Annual report'))

    def test_age_uses_the_fiscal_year_of_the_source(self):
        self.assertEqual((63, 2025), el.age_now({'value': 62, 'source_date': 'FY2025'}))


def make_db(path, roles_by_person):
    db = sqlite3.connect(path)
    db.executescript('''
        create table people (id text, slug text, updated text, roles text, merged_into text, gender text, nationality text,
                             estimated_age integer, education_summary text, key_qualifications text, last_updated text,
                             is_manually_edited integer default 0);
        create table organisations (id text, org_id text, name text, full_name text);
        create table person_history (id text, person text, company text, role_title text, role_title_raw text,
                                     appointment_status text, revision integer, legacy_payload_json text);
        create table deletions (slug text);''')
    db.executemany('insert into organisations values (?,?,?,?)', [('o1', 'ORG1', 'Maybank', 'Malayan Banking Berhad'),
                                                                 ('o2', 'ORG2', 'Alpha', 'Alpha Holdings Berhad')])
    for pid, (extra, roles) in roles_by_person.items():
        db.execute('insert into people (id, slug, updated, roles, merged_into, gender, nationality, estimated_age, '
                   'education_summary, key_qualifications, last_updated) values (?,?,?,?,?,?,?,?,?,?,?)',
                   (pid, pid, '2026-09-29 01:00:00', json.dumps(roles), '', extra.get('gender', ''), '', 0, '', '', ''))
    db.commit()
    db.close()


def current_role(title, org_id, org_name):
    return {'role_title': title, 'org_id': org_id, 'organization': org_name, 'is_current': True, 'status': 'active',
            'year_from': ''}


class FakeWriter:
    def __init__(self, people, history=None):
        self.people = {p['id']: dict(p) for p in people}
        self.history = dict(history or {})
        self.ledger, self.updates = [], []

    def get(self, collection, rid):
        return dict((self.people if collection == 'people' else self.history)[rid])

    def log(self, entry):
        self.ledger.append(entry)

    def update(self, collection, rid, fields, before, op):
        self.updates.append((collection, rid, fields))
        target = self.people if collection == 'people' else self.history
        target[rid] = {**target[rid], **fields}
        if collection == 'people':
            target[rid]['updated'] = f"changed-{len(self.updates)}"

    def create_missing(self, collection, record, op):
        if record['id'] in self.history:
            return False
        self.history[record['id']] = record
        return True


class PlanAndApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / 'data.db'
        make_db(self.db, {
            'p1': ({}, [current_role('Chief Executive Officer', 'ORG2', 'Alpha Holdings Berhad')]),
            'p2': ({'gender': 'Female'}, [current_role('Director', 'ORG1', 'Malayan Banking Berhad'),
                                          current_role('Director', 'ORG2', 'Alpha Holdings Berhad')]),
            'p3': ({}, []),
        })
        decisions = {'people': [
            {'person_id': 'p1', 'full_name': 'One', 'status': 'found', 'approved_facts': [
                fact('gender', 'male'), fact('nationality', 'malaysian'), fact('age', 60, as_of='2024-01-01'),
                fact('date_of_appointment', '2021-06-15'),
                career('Chief Financial Officer', 'Malayan Banking Berhad', 2010, 2015),
                career('Various positions', 'Maybank'),
                career('Chairman', 'Alpha Holdings Berhad'),                      # the current role's organisation
                career('Director', 'Beta Sdn Bhd', 2018)]},                       # started, no end: may still be held
            {'person_id': 'p2', 'full_name': 'Two', 'status': 'found', 'approved_facts': [
                fact('gender', 'male'), fact('date_of_appointment', '2020-01-01')]},
            {'person_id': 'p3', 'full_name': 'Three', 'status': 'ambiguous', 'approved_facts': [fact('gender', 'male')]}]}
        self.decisions = self.dir / 'decisions.json'
        scorer = evaluator()
        for person in decisions['people']:
            for f in person['approved_facts']:
                f['verification'] = scorer.evaluate(person, f['field'], f, f['quote'])
        self.decisions.write_text(json.dumps(decisions), encoding='utf-8')
        self.plan = el.build_plan(self.decisions, self.db, scan_date='2026-10-01')

    def tearDown(self):
        self.tmp.cleanup()

    def op(self, person):
        return next(o for o in self.plan['ops'] if o['person'] == person)

    def test_plan_fills_empty_fields_and_never_overwrites(self):
        self.assertEqual({'gender': 'Male', 'nationality': 'Malaysian', 'estimated_age': 62}, self.op('p1')['fields'])
        # p2 already has a gender, and its two current roles make the appointment date ambiguous: nothing to load.
        self.assertFalse(any(o['person'] == 'p2' for o in self.plan['ops']))
        self.assertTrue(any('Two: gender' in x for x in self.plan['skipped']['field_already_set']))

    def test_role_filters(self):
        roles = self.op('p1')['past_roles']
        self.assertEqual(['Chief Financial Officer'], [r['role_title'] for r in roles])
        self.assertEqual('ORG1', roles[0]['org_id'])                   # resolved to the organisation record
        self.assertEqual((2010, 2015, False, 'ended'), (roles[0]['year_from'], roles[0]['year_to'], roles[0]['is_current'], roles[0]['status']))
        skipped = self.plan['skipped']
        self.assertEqual(1, len(skipped['career_vague_or_incomplete']))
        self.assertEqual(1, len(skipped['career_is_current_role']))
        self.assertEqual(1, len(skipped['career_open_ended']))

    def test_appointment_date_needs_exactly_one_current_role(self):
        self.assertEqual({'role_index': 0, 'year': 2021, 'month': 6, 'day': 15, 'precision': 'day', 'history_ids': []},
                         self.op('p1')['start'])
        self.assertTrue(any('Two' in x for x in self.plan['skipped']['appointment_role_not_unique']))

    def test_ambiguous_identities_are_excluded_unless_asked(self):
        self.assertFalse(any(o['person'] == 'p3' for o in self.plan['ops']))
        self.assertEqual(['Three'], self.plan['skipped']['identity_ambiguous'])

    def apply(self, writer):
        return el.apply_plan(self.plan, writer)

    def fake(self):
        p1 = {'id': 'p1', 'updated': '2026-09-29 01:00:00', 'gender': '', 'nationality': '', 'estimated_age': 0,
              'roles': [current_role('Chief Executive Officer', 'ORG2', 'Alpha Holdings Berhad')], 'last_updated': ''}
        return FakeWriter([p1, {'id': 'p2', 'updated': '2026-09-29 01:00:00', 'roles': [], 'last_updated': ''}])

    def test_apply_writes_once_and_a_rerun_writes_nothing(self):
        w = self.fake()
        first = self.apply(w)
        self.assertEqual(1, first['people_updated'])
        person = w.people['p1']
        self.assertEqual(('Male', 'Malaysian', 62), (person['gender'], person['nationality'], person['estimated_age']))
        self.assertEqual(2021, person['roles'][0]['year_from'])
        self.assertEqual(['Chief Executive Officer', 'Chief Financial Officer'], [r['role_title'] for r in person['roles']])
        self.assertEqual(1, len(w.history))
        writes = len(w.updates)
        second = self.apply(w)
        self.assertEqual(writes, len(w.updates))                       # nothing written again
        self.assertEqual(1, len(w.history))
        self.assertEqual(0, second.get('people_updated', 0))

    def test_ledger_records_prior_state_and_the_facts_behind_each_change(self):
        w = self.fake()
        self.apply(w)
        self.assertEqual('enrich_facts', w.ledger[0]['op'])
        self.assertIn('estimated_age', w.ledger[0]['facts'])

    def test_a_record_changed_since_planning_is_skipped(self):
        w = self.fake()
        w.people['p1']['updated'] = 'someone-else-edited-it'
        result = self.apply(w)
        self.assertEqual(1, result['skipped_changed'])
        self.assertEqual([], w.updates)


if __name__ == '__main__':
    unittest.main()
