"""Offline regression tests for reviewed plans and interrupted monthly writes."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from talent_ingest import monthly_load as ml


class MemoryWriter:
    def __init__(self, person, histories, fail_history=False):
        self.rows = {'people': {'p': deepcopy(person)},
                     'person_history': {h['id']: deepcopy(h) for h in histories}}
        self.fail_history = fail_history
        self.writes = []

    def get(self, collection, rid):
        return deepcopy(self.rows[collection][rid])

    def log(self, entry):
        pass

    def update(self, collection, rid, fields, before, op):
        if collection == 'person_history' and self.fail_history:
            self.fail_history = False
            raise RuntimeError('interrupted history write')
        self.rows[collection][rid].update(deepcopy(fields))
        self.writes.append((collection, rid))


class MonthlyLoadTests(unittest.TestCase):
    def setUp(self):
        self.role = {'org_id': 'ORG1', 'organization': 'Company A', 'role_title': 'Director',
                     'is_current': True, 'status': 'active', 'primary_role': True, 'role_category': 'board'}
        self.person = {'id': 'p', 'slug': 'person', 'updated': 'baseline', 'roles': [self.role],
                       'current_primary_role': 'Director', 'current_primary_org_id': 'ORG1',
                       'current_primary_org': 'Company A', 'is_chairman': False}
        self.history = {'id': 'h', 'person': 'p', 'company': 'a', 'role_title': 'Director',
                        'role_title_raw': 'Director', 'appointment_status': 'current'}
        self.op = {'op': 'change_title', 'person': 'p', 'role_index': 0,
                   'before_role': deepcopy(self.role), 'company': 'a',
                   'old_title': 'Director', 'new_title': 'Chairman', 'source': 'https://example.org',
                   'items': ['i'], 'expected_updated': 'baseline'}
        self.plan = {'scan': 'monthly_scan_202612', 'scan_date': '2026-12-01',
                     'ops': [self.op], 'history_title_rows': {'p#0': ['h']},
                     'orgs': {'ORG1': [{'id': 'a', 'org_id': 'ORG1'}]}}

    def test_dates_and_notes_use_the_reviewed_scan(self):
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['people']['p']['last_updated'], '2026-12-01')
        self.assertEqual(w.rows['person_history']['h']['last_verified_at'], '2026-12-01 00:00:00.000Z')
        self.assertIn('2026-12-01', w.rows['people']['p']['roles'][0]['notes'])

    def test_history_identity_is_stable_per_scan(self):
        plan = {**self.plan, 'db_sha256': 'hash'}
        first = ml.history_for(self.person, [self.role], plan)[0]
        self.assertEqual(first, ml.history_for(self.person, [self.role], plan)[0])
        other = ml.history_for(self.person, [self.role], {**plan, 'scan': 'monthly_scan_202701',
                                                       'scan_date': '2027-01-02'})[0]
        self.assertNotEqual(first['id'], other['id'])
        self.assertEqual(first['migration_key'], 'monthly_scan_202612:' + first['id'])
        self.assertEqual(first['first_observed_at'], '2026-12-01 00:00:00.000Z')
        self.assertEqual(other['last_verified_at'], '2027-01-02 00:00:00.000Z')

    def test_missing_or_invalid_scan_metadata_prevents_writes(self):
        for date in (None, '', '2026-02-30', '20261201'):
            with self.subTest(date=date):
                plan = {**self.plan, 'scan_date': date}
                w = MemoryWriter(self.person, [self.history])
                with self.assertRaises(ValueError):
                    ml.apply_plan(plan, w)
                self.assertEqual(w.writes, [])

    def test_planner_limits_title_history_to_current_company(self):
        histories = [self.history,
                     {**self.history, 'id': 'other_company', 'company': 'b'},
                     {**self.history, 'id': 'ended_episode', 'appointment_status': 'ended'}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'review/packets').mkdir(parents=True)
            (root / 'review/review_results.json').write_text(json.dumps({'verdicts': {'i': {'final': 'correct'}}}))
            (root / 'review/packets/a.json').write_text(json.dumps({'org_id': 'ORG1', 'company': 'Company A',
                'items': [{'item_id': 'i', 'bucket': 'title_change', 'person_id': 'p',
                           'title': 'Chairman', 'source_url': 'https://example.org'}]}))
            orgs = [{'id': 'a', 'org_id': 'ORG1', 'name': 'Company A', 'full_name': 'Company A'}]
            with patch.object(ml, 'read_db', return_value=({'p': self.person}, orgs, histories, set())), \
                 patch.object(ml, 'sha256_file', return_value='hash'):
                plan = ml.build_plan(root, root / 'unused.db', [], scan_date='2026-12-01')
        self.assertEqual(plan['history_title_rows'], {'p#0': ['h']})
        self.assertEqual(plan['scan'], 'monthly_scan_20261201')
        self.assertEqual(plan['scan_date'], '2026-12-01')

    def test_title_change_refreshes_primary_and_flags(self):
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        p = w.rows['people']['p']
        self.assertEqual(p['current_primary_role'], 'Chairman')
        self.assertTrue(p['is_chairman'])

    def test_title_retry_completes_history_without_rewriting_person(self):
        w = MemoryWriter(self.person, [self.history], fail_history=True)
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            ml.apply_plan(self.plan, w)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['person_history']['h']['role_title'], 'Chairman')
        self.assertEqual(w.writes.count(('people', 'p')), 1)
        writes = list(w.writes)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.writes, writes)

    def test_end_retry_completes_history_without_rewriting_person(self):
        self.plan['ops'] = [{'op': 'end_role', 'person': 'p', 'role_indexes': [0],
            'before_roles': [deepcopy(self.role)],
            'role_title': 'Director', 'end': [2026, 9, 'month'], 'reason': 'Departure confirmed',
            'source': 'https://example.org', 'history_ids': ['h'], 'items': ['i']}]
        w = MemoryWriter(self.person, [self.history], fail_history=True)
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            ml.apply_plan(self.plan, w)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['person_history']['h']['appointment_status'], 'ended')
        self.assertEqual(w.rows['person_history']['h']['end_month'], 9)
        self.assertEqual(w.writes.count(('people', 'p')), 1)
        writes = list(w.writes)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.writes, writes)

    def test_changed_title_is_held_without_writes(self):
        self.person['roles'][0]['role_title'] = 'CEO'
        w = MemoryWriter(self.person, [self.history])
        self.assertEqual(ml.apply_plan(self.plan, w), {'skipped_changed': 1})
        self.assertEqual(w.writes, [])

    def test_secondary_title_preserves_primary_role(self):
        self.person['roles'].append({**self.role, 'org_id': 'ORG2', 'role_title': 'CEO', 'primary_role': True})
        self.person['roles'][0]['primary_role'] = False
        self.op['before_role'] = deepcopy(self.person['roles'][0])
        self.person.update(current_primary_role='CEO', current_primary_org_id='ORG2')
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['people']['p']['current_primary_role'], 'CEO')

    def test_old_plan_cannot_change_other_company_or_ended_history(self):
        histories = [self.history,
                     {**self.history, 'id': 'other', 'company': 'b'},
                     {**self.history, 'id': 'ended', 'appointment_status': 'ended'}]
        self.plan['history_title_rows']['p#0'] = ['h', 'other', 'ended']
        w = MemoryWriter(self.person, histories)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['person_history']['h']['role_title'], 'Chairman')
        for hid in ('other', 'ended'):
            self.assertEqual(w.rows['person_history'][hid]['role_title'], 'Director')

    def test_title_category_and_flags_change_together(self):
        self.op['new_title'] = 'Chief Executive Officer'
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        p = w.rows['people']['p']
        self.assertEqual(p['roles'][0]['role_category'], 'executive')
        self.assertTrue(p['is_csuite'])
        self.assertFalse(p['is_board_member'])

    def test_inconclusive_title_classification_preserves_known_category(self):
        self.op['new_title'] = 'Board Member'
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['people']['p']['roles'][0]['role_category'], 'board')
        self.assertTrue(w.rows['people']['p']['is_board_member'])

    def test_primary_title_updates_even_without_primary_role_marker(self):
        self.person['roles'][0].pop('primary_role')
        self.op['before_role'] = deepcopy(self.person['roles'][0])
        self.person['roles'].insert(0, {**self.role, 'org_id': 'ORG2', 'role_title': 'CEO'})
        self.op['role_index'] = 1
        self.plan['history_title_rows'] = {'p#1': ['h']}
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['people']['p']['current_primary_org_id'], 'ORG1')
        self.assertEqual(w.rows['people']['p']['current_primary_role'], 'Chairman')

    def test_retry_after_second_history_failure_preserves_completed_history(self):
        self.plan['history_title_rows']['p#0'].append('h2')
        w = MemoryWriter(self.person, [self.history, {**self.history, 'id': 'h2'}])
        update = w.update

        def fail_second(collection, rid, fields, before, op):
            if rid == 'h2':
                raise RuntimeError('second history failed')
            return update(collection, rid, fields, before, op)

        with patch.object(w, 'update', side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, 'second history'):
                ml.apply_plan(self.plan, w)
        ml.apply_plan(self.plan, w)
        self.assertEqual(w.rows['person_history']['h2']['role_title'], 'Chairman')
        self.assertEqual(w.writes.count(('person_history', 'h')), 1)

    def test_reordered_same_title_roles_keep_company_identity(self):
        self.person['roles'].insert(0, {**self.role, 'org_id': 'ORG2', 'organization': 'Company B'})
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertEqual([(r['org_id'], r['role_title']) for r in w.rows['people']['p']['roles']],
                         [('ORG2', 'Director'), ('ORG1', 'Chairman')])

    def test_changed_episode_and_ambiguous_duplicate_are_held(self):
        for roles in ([{**self.role, 'year_from': 2025}], [self.role, deepcopy(self.role)]):
            with self.subTest(roles=roles):
                w = MemoryWriter({**self.person, 'roles': roles}, [self.history])
                self.assertEqual(ml.apply_plan(self.plan, w), {'skipped_changed': 1})
                self.assertEqual(w.writes, [])

    def test_plan_without_role_snapshot_is_held(self):
        del self.op['before_role']
        w = MemoryWriter(self.person, [self.history])
        self.assertEqual(ml.apply_plan(self.plan, w), {'skipped_changed': 1})
        self.assertEqual(w.writes, [])

    def test_departure_reordered_roles_preserves_other_company(self):
        self.plan['ops'] = [{'op': 'end_role', 'person': 'p', 'role_indexes': [0],
            'before_roles': [deepcopy(self.role)], 'role_title': 'Director', 'end': [2026, 9, 'month'],
            'reason': 'Confirmed', 'source': 'https://example.org', 'history_ids': ['h'], 'items': ['i']}]
        self.person['roles'].insert(0, {**self.role, 'org_id': 'ORG2'})
        w = MemoryWriter(self.person, [self.history])
        ml.apply_plan(self.plan, w)
        self.assertTrue(w.rows['people']['p']['roles'][0]['is_current'])
        self.assertFalse(w.rows['people']['p']['roles'][1]['is_current'])
