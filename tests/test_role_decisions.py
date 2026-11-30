import importlib
import json
from pathlib import Path
import unittest
import unittest.mock
import test_deterministic_extraction as fixtures
from talent_ingest.artifacts import utc_now
from talent_ingest.identity import review
import hashlib


class RoleDecisionFixture(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1] / 'talent_ingest/role_decisions.py').exists(), 'role decision stage missing')
        self.module = importlib.import_module('talent_ingest.role_decisions')
        self.decisions_module = importlib.import_module('talent_ingest.decisions')
        self.fixture = fixtures.DeterministicExtraction()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        extraction = self.fixture.module.extract(self.fixture.snapshot(), 'ORG00417')
        people = self.root / 'people'
        people.mkdir()
        (people / 'person.json').write_text(json.dumps({'full_name': 'Example Person', 'roles': []}), encoding='utf-8')
        # A second, unrelated baseline member: lets tamper tests retarget an approved change at a
        # *valid* existing person, which is the dangerous case (an unknown id is refused anyway).
        (people / 'bystander.json').write_text(json.dumps(
            {'full_name': 'Unrelated Bystander',
             'roles': [{'org_id': 'ORG_ELSEWHERE', 'role_title': 'CEO', 'is_current': True}]}), encoding='utf-8')
        from pb_fixtures import from_people
        self.pb_cache = from_people(people)
        self.review = review(extraction['attempt_path'], self.pb_cache)
        self.review_path = Path(self.review['review_path'])

    def confirmed_decision_path(self):
        """Confirm the one unambiguous candidate (Example Person, board seat addition) and
        complete both checks so identity status reaches ready_for_role_review."""
        spec = self.decisions_module.make_template(self.review_path)
        spec['reviewer'] = 'Test Reviewer'
        board_row = next(d for d in spec['decisions'] if d['section'] == 'board')
        other_rows = [d for d in spec['decisions'] if d is not board_row]
        board_row.update(disposition='confirm_identity', person_ref='person',
                          rationale='Matches existing board member', evidence_urls=['https://www.cimb.com/profile'])
        for row in other_rows:
            row.update(disposition='reject', rationale='Not enough evidence this cycle')
        spec['checks']['status'].update(status='completed', checked_at=utc_now(),
                                         note='Organisation status checked', evidence_urls=['https://www.cimb.com/'])
        news_path = self.root / 'news.json'
        news_path.write_text(json.dumps({'status': 'success_empty', 'query': 'CIMB', 'checked_at': utc_now(),
                                          'window_days': 180, 'completed_languages': ['en', 'ms'], 'errors': [], 'items': []}), encoding='utf-8')
        spec['checks']['news'].update(status='completed', artifact_path=str(news_path),
                                       artifact_sha256=hashlib.sha256(news_path.read_bytes()).hexdigest(),
                                       query='CIMB', note='Reviewed relevance to CIMB')
        input_path = self.root / 'decision_input.json'
        input_path.write_text(json.dumps(spec), encoding='utf-8')
        from unittest.mock import patch, Mock
        with patch('talent_ingest.pocketbase.Client.from_env', return_value=Mock(url='https://pb.example')), \
             patch('talent_ingest.pocketbase.refresh', return_value=self.pb_cache):
            result = self.decisions_module.record(input_path, live_check=True)
        self.assertEqual(result['status'], 'ready_for_role_review')
        return Path(result['decision_path'])

    def role_template(self):
        return self.module.make_role_template(self.confirmed_decision_path())

    def save(self, spec):
        p = self.root / 'role_input.json'
        p.write_text(json.dumps(spec), encoding='utf-8')
        return p


class RoleDecisionTemplate(RoleDecisionFixture):
    def test_template_offers_exactly_the_confirmed_role_changing_proposal(self):
        template = self.role_template()
        self.assertEqual(len(template['rows']), 1)
        row = template['rows'][0]
        self.assertEqual(row['person_ref'], 'person')
        self.assertEqual(row['action'], 'pending')
        self.assertEqual(row['before_roles'], [])

    def test_not_observed_rows_never_offered_as_decisions(self):
        template = self.role_template()
        row_refs = {row['person_ref'] for row in template['rows']}
        for entry in template['not_observed_reference']:
            self.assertNotIn(entry['person_ref'], row_refs)
        self.assertNotIn('end_role', {row['action'] for row in template['rows']})

    def test_identity_incomplete_refuses_template(self):
        spec = self.decisions_module.make_template(self.review_path)
        input_path = self.root / 'pending_input.json'
        input_path.write_text(json.dumps(spec), encoding='utf-8')
        result = self.decisions_module.record(input_path, dry_run=True)
        self.assertEqual(result['status'], 'pending_review')
        # A pending (never recorded) identity decision has no decision_path/file at all.
        with self.assertRaises(ValueError):
            self.module.make_role_template(self.review_path)


class RoleDecisionRecording(RoleDecisionFixture):
    def test_pending_template_is_not_ready(self):
        template = self.role_template()
        result = self.module.record_role_decisions(self.save(template), dry_run=True)
        self.assertEqual(result['status'], 'pending_review')

    def test_add_role_requires_evidence_and_effective_date(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page')
        with self.assertRaises(ValueError):
            self.module.record_role_decisions(self.save(template), dry_run=True)

    def test_complete_add_role_is_ready_after_live_check(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                    effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        from unittest.mock import patch, Mock
        with patch('talent_ingest.pocketbase.Client.from_env', return_value=Mock(
                get_json=lambda path, params: {'revision': 0})):
            result = self.module.record_role_decisions(self.save(template), dry_run=True, live_check=True)
        self.assertEqual(result['status'], 'ready_for_apply')
        self.assertEqual(result['rows'][0]['after']['role_title'], 'Independent Director')
        self.assertIsNone(result['rows'][0]['before'])

    def test_end_role_never_auto_suggested_and_requires_manual_evidence(self):
        template = self.role_template()
        self.assertEqual(template['rows'][0]['action'], 'pending')
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='end_role', rationale='Left the board')
        with self.assertRaises(ValueError):
            self.module.record_role_decisions(self.save(template), dry_run=True)

    def test_tampered_identity_decision_after_recording_is_rejected(self):
        decision_path = self.confirmed_decision_path()
        template = self.module.make_role_template(decision_path)
        data = json.loads(decision_path.read_text(encoding='utf-8'))
        data['decisions'][0]['person_ref'] = 'someone_else'
        decision_path.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaises(ValueError):
            self.module.record_role_decisions(self.save(template), dry_run=True)

    def test_dry_run_is_read_only(self):
        template = self.role_template()
        path = self.save(template)
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.module.record_role_decisions(path, dry_run=True)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_two_role_changes_for_the_same_person_in_one_batch_is_rejected(self):
        """Each row's baseline is observed independently at live-check time; applying the first
        would bump the revision the second was checked against, so a same-cycle batch touching
        one person twice is rejected at record time rather than guaranteed to partial-fail later."""
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        original_row = template['rows'][0]
        original_row.update(action='add_role', rationale='First change', effective_on='2026-01-01',
                             evidence_urls=['https://www.cimb.com/profile'])
        second_row = {**original_row, 'proposal_id': 'synthetic-second-proposal',
                      'action': 'add_role', 'rationale': 'Second change on the same person'}
        template['rows'].append(second_row)
        original_proposal = next(p for p in self.review['proposals'] if self.decisions_module.proposal_id(p) == original_row['proposal_id'])
        with unittest.mock.patch.object(
                self.module, 'confirmed_role_targets',
                return_value=[({'proposal_id': original_row['proposal_id'], 'person_ref': 'person'}, original_proposal),
                              ({'proposal_id': 'synthetic-second-proposal', 'person_ref': 'person'}, original_proposal)]):
            with self.assertRaisesRegex(ValueError, 'same person'):
                self.module.record_role_decisions(self.save(template), dry_run=True)

    def test_ambiguous_identity_is_refused_even_when_the_decision_file_confirms_it(self):
        """confirmed_role_targets is the single gate both the record and apply stages go through,
        so an ambiguous proposal cannot become an applyable role change by editing a file."""
        saved = {'decisions': [{'proposal_id': 'pid-1', 'disposition': 'confirm_identity', 'person_ref': 'person'}]}
        proposal = {'source_row': {'source_display_name': 'A', 'source_position': 'Director', 'section': 'board'},
                    'identity_status': 'ambiguous', 'proposed_action': 'review_identity'}
        with unittest.mock.patch.object(self.module, 'proposal_id', return_value='pid-1'):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                self.module.confirmed_role_targets(saved, {'proposals': [proposal]})

    def test_rows_must_match_confirmed_targets_exactly(self):
        template = self.role_template()
        template['rows'].append({**template['rows'][0], 'proposal_id': 'not-a-real-id'})
        with self.assertRaises(ValueError):
            self.module.record_role_decisions(self.save(template), dry_run=True)


if __name__ == '__main__':
    unittest.main()
