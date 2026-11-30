"""The Jev gate must fail closed before any canonical write."""
import json
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from scripts import verify_enrichment as ve, build_signoff
from scripts import jev_score
from talent_ingest import enrichment_load as el
from talent_ingest import jev, automated_etl
from test_enrichment_load import make_db, FakeWriter


class TextSources:
    def verify_bursa(self, line, field, fact):
        return None

    def text(self, url):
        return ve.norm('Jane Tan is Malaysian. John Other is British.'), 'ok'


class GateRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fact = {'value': 'Malaysian', 'source_url': 'https://example.my/profile',
                     'quote': 'Jane Tan is Malaysian.'}
        self.person = {'person_id': 'p1', 'full_name': 'Jane Tan', 'status': 'found',
                       'facts': {'nationality': self.fact}}

    def test_rule_pass_without_jev_key_is_held(self):
        path = self.root/'facts.jsonl'
        path.write_text(json.dumps(self.person), encoding='utf-8')
        with patch.dict('os.environ', {}, clear=True):
            totals, _, target = ve.verify(path, TextSources())
        self.assertEqual(totals['verified'], 0)
        check = json.loads(target.read_text(encoding='utf-8'))['checks'][0]
        self.assertFalse(check['verified'])
        self.assertEqual(check['reason'], 'jev_missing_key')
        self.assertTrue(target.with_name('facts.held.jsonl').exists())

    def test_old_approved_fact_without_jev_receipt_cannot_enter_plan(self):
        db = self.root/'data.db'
        make_db(db, {'p1': ({}, [])})
        decisions = self.root/'decisions.json'
        decisions.write_text(json.dumps({'people': [{**self.person,
            'approved_facts': [{'field': 'nationality', **self.fact}]}]}), encoding='utf-8')
        plan = el.build_plan(decisions, db)
        self.assertEqual(plan['ops'], [])
        self.assertEqual(plan['held'][0]['reason'], 'jev_missing_evaluation')

    def test_old_plan_cannot_bypass_gate_at_apply(self):
        plan = {'ops': [{'op': 'enrich_person', 'person': 'p1', 'name': 'Jane Tan',
                        'expected_updated': 'old', 'fields': {'nationality': 'Malaysian'},
                        'field_facts': {}, 'start': None, 'past_roles': []}], 'scan_date': '2026-10-31'}
        writer = FakeWriter([{'id': 'p1', 'updated': 'old', 'roles': [], 'nationality': ''}])
        with self.assertRaisesRegex(ValueError, 'Jev'):
            el.apply_plan(plan, writer)
        self.assertEqual(writer.updates, [])

    def test_legacy_verified_flag_cannot_enable_signoff_checkbox(self):
        html = build_signoff.render_person('p1', {'research': self.person, 'context': {},
            'checks': [{'field': 'nationality', 'fact': self.fact, 'verified': True,
                        'reason': 'ok', 'jev': .99}]})
        self.assertNotIn('class="tick', html)

    def evaluator(self, score=.95):
        response = Mock(status_code=200)
        response.json.return_value = {'answers': {'supported': {'noul': score}}}
        return jev.Evaluator(key='test-only', post=Mock(return_value=response), sleep=lambda _: None)

    def verify(self, evaluator):
        path = self.root/'facts.jsonl'
        path.write_text(json.dumps(self.person), encoding='utf-8')
        _, _, target = ve.verify(path, TextSources(), evaluator=evaluator)
        return json.loads(target.read_text(encoding='utf-8'))

    def test_passing_fact_survives_signoff_plan_apply(self):
        row = self.verify(self.evaluator(.8))
        check = row['checks'][0]
        self.assertTrue(check['verified'])
        html = build_signoff.render_person('p1', {'research': self.person, 'context': {}, 'checks': row['checks']})
        self.assertIn('class="tick', html)
        exported = {**self.fact, 'field': 'nationality', 'verification': check['verification']}
        db = self.root/'data.db'; make_db(db, {'p1': ({}, [])})
        decisions = self.root/'decisions.json'
        decisions.write_text(json.dumps({'people': [{**self.person, 'approved_facts': [exported]}]}), encoding='utf-8')
        plan = el.build_plan(decisions, db)
        writer = FakeWriter([{'id': 'p1', 'updated': '2026-09-29 01:00:00', 'roles': [], 'nationality': ''}])
        self.assertEqual(el.apply_plan(plan, writer)['people_updated'], 1)
        self.assertEqual(writer.people['p1']['nationality'], 'Malaysian')
        changed = copy.deepcopy(plan); changed['ops'][0]['fields']['nationality'] = 'British'
        with self.assertRaisesRegex(ValueError, 'Jev'):
            el.apply_plan(changed, writer)

    def test_flagged_sibling_is_held_and_visible_without_blocking_pass(self):
        self.person['facts']['gender'] = {'value': 'male', 'source_url': self.fact['source_url'],
            'quote': 'Jane Tan is Malaysian.'}
        # This sibling fails the source rule, so it must not be rescued by a model.
        evaluator = self.evaluator()
        row = self.verify(evaluator)
        self.assertEqual([c['verified'] for c in row['checks']], [True, False])
        self.assertEqual(evaluator.post.call_count, 1)
        rendered = build_signoff.render_person('p1', {'research': self.person, 'context': {}, 'checks': row['checks']})
        self.assertIn('value not supported by its quote', rendered)
        flagged = self.verify(self.evaluator(.79))
        self.assertFalse(flagged['checks'][0]['verified'])
        self.assertEqual(flagged['checks'][0]['reason'], 'jev_flagged')
        held = json.loads((self.root/'facts.held.jsonl').read_text(encoding='utf-8'))
        self.assertEqual(len(held['checks']), 2)

    def test_modified_fact_person_page_or_quote_invalidates_receipt(self):
        receipt = self.verify(self.evaluator())['checks'][0]['verification']
        for key, value in [('value', 'British'), ('page', 2), ('quote', 'Other quote'),
                           ('source_url', 'https://example.my/other'), ('evidence_manifest', 'new.json')]:
            with self.subTest(key=key):
                self.assertEqual(jev.hold_reason(self.person, 'nationality', {**self.fact, key: value}, receipt),
                                 'jev_stale_evaluation')
        self.assertEqual(jev.hold_reason({**self.person, 'person_id': 'p2'}, 'nationality', self.fact, receipt),
                         'jev_stale_evaluation')

    def test_invalid_api_scores_and_responses_fail_closed(self):
        for score in [None, True, '0.99', float('nan'), float('inf'), -1, 1.01]:
            with self.subTest(score=score):
                self.assertFalse(self.verify(self.evaluator(score))['checks'][0]['verified'])
        evaluator = self.evaluator(); evaluator.post.return_value.json.return_value = {}
        self.assertEqual(self.verify(evaluator)['checks'][0]['reason'], 'jev_invalid_response')

    def test_transport_error_and_missing_key_do_not_send_secrets_to_artifacts(self):
        import requests
        evaluator = self.evaluator()
        evaluator.post.side_effect = requests.Timeout('secret-should-not-be-logged')
        row = self.verify(evaluator)
        self.assertEqual(row['checks'][0]['reason'], 'jev_transport_error')
        self.assertEqual(evaluator.post.call_count, 3)
        self.assertNotIn('secret-should-not-be-logged', json.dumps(row))
        self.assertNotIn('test-only', json.dumps(row))

    def test_cache_reuses_low_score_but_changed_claim_requires_new_evaluation(self):
        evaluator = self.evaluator(.2); evaluator.cache_dir = self.root/'cache'
        self.verify(evaluator); self.verify(evaluator)
        self.assertEqual(evaluator.post.call_count, 1)
        self.fact['source_date'] = '2026-10-31'
        self.verify(evaluator)
        self.assertEqual(evaluator.post.call_count, 2)

    def test_error_receipt_with_missing_reason_cannot_pass(self):
        receipt = self.verify(self.evaluator())['checks'][0]['verification']
        receipt.update(score=None, status='error', reason=None)
        self.assertIsNotNone(jev.hold_reason(self.person, 'nationality', self.fact, receipt))

    def test_claims_include_role_company_and_career_dates(self):
        claim = jev.claim_of('career_history', {'role_title': 'CFO', 'organization': 'Alpha', 'year_from': 2015, 'year_to': 2020})
        for value in ('CFO', 'Alpha', '2015', '2020'): self.assertIn(value, claim)
        claim = jev.claim_of('resignation', {'role_title': 'CEO', 'company': 'Alpha', 'effective_date': '2026-10-01'})
        for value in ('resigned', 'CEO', 'Alpha', '2026-10-01'): self.assertIn(value, claim)

    def test_automatic_role_workflow_holds_missing_jev(self):
        person = {'id': 'p1', 'full_name': 'Jane Tan', 'roles': []}
        review = {'org_id': 'ORG1', 'company': 'Alpha', 'pb_url': 'https://pb.example',
                  'observed_at': '2026-10-31', 'proposals': [{
                      'candidate_person_ref': 'p1', 'identity_status': 'candidate',
                      'proposed_action': 'review_role_addition', 'source_row': {
                          'source_display_name': 'Jane Tan', 'source_position': 'CEO',
                          'section': 'management', 'source_profile_url': 'https://example.my/profile'}}]}
        plan = automated_etl.plan_rows(review, {'p1': person})
        self.assertEqual(plan['operations'], [])
        self.assertEqual(plan['held'][0]['reason'], 'jev_missing_evaluation')

    def test_score_command_does_not_reuse_legacy_person_index_score(self):
        path = self.root/'facts.verified.jsonl'
        path.write_text(json.dumps({**self.person, 'checks': [{'field': 'nationality',
            'fact': self.fact, 'verified': True, 'reason': 'ok'}]}), encoding='utf-8')
        path.with_name('facts.jev.jsonl').write_text(json.dumps({'person_id': 'p1', 'index': 0,
            'field': 'nationality', 'jev': .99})+'\n', encoding='utf-8')
        provider = self.evaluator(.1).post
        with patch('requests.post', provider):
            jev_score.score_file(path, 'test-only', TextSources())
        check = json.loads(path.read_text(encoding='utf-8'))['checks'][0]
        self.assertFalse(check['verified'])
        self.assertEqual(check['reason'], 'jev_flagged')
        self.assertEqual(provider.call_count, 1)

    def test_bursa_context_pins_manifest_and_page_without_http(self):
        from talent_ingest import bursa
        from test_bursa import COMPANY, PDF, SOURCE, listing, filing
        store = bursa.EvidenceStore(self.root/'bursa')
        attachment = store.attachment(PDF, 'Annual Report.pdf', b'%PDF-test',
                                      ['Jane Tan is British.', 'Jane Tan is Malaysian.'])
        captured = store.save(COMPANY, listing(), SOURCE,
            filing()+f'<a href="{PDF}">Annual Report.pdf</a>', [attachment], [])
        fact = {**self.fact, 'source_url': PDF, 'page': 2, 'evidence_manifest': str(captured)}
        store.save(COMPANY, listing(), SOURCE, filing(), [], [{'error': 'failed refresh'}])
        sources = ve.Sources(bursa_store=self.root/'bursa')
        with patch.object(sources, 'text', side_effect=AssertionError('No fallback')):
            self.assertEqual(ve.evidence_context(sources, fact), 'jane tan is malaysian.')
            self.assertIsNone(ve.evidence_context(sources, {**fact, 'page': 1}))
            self.assertIsNone(ve.evidence_context(sources, {**fact, 'page': False}))
        attachment_path = self.root/'bursa'/'blobs'/attachment['pdf_sha256']
        attachment_path.write_bytes(b'corrupt')
        self.assertIsNone(ve.evidence_context(sources, fact))

    def test_http_retries_are_bounded_and_failed_results_are_retryable(self):
        evaluator = self.evaluator()
        evaluator.post.return_value.status_code = 503
        self.assertEqual(self.verify(evaluator)['checks'][0]['reason'], 'jev_http_503')
        self.assertEqual(evaluator.post.call_count, 3)
        evaluator.post.return_value.status_code = 200
        self.assertTrue(self.verify(evaluator)['checks'][0]['verified'])
        self.assertEqual(evaluator.post.call_count, 4)

    def test_low_jev_sibling_is_excluded_from_plan_without_blocking_pass(self):
        from jev_fixtures import response
        self.person['facts']['nationality'] = [self.fact, {
            'value': 'British', 'source_url': self.fact['source_url'], 'quote': 'John Other is British.'}]
        scorer = self.evaluator()
        scorer.post.side_effect = [response(.95), response(.1)]
        row = self.verify(scorer)
        self.assertEqual([c['verified'] for c in row['checks']], [True, False])
        # Even a manually assembled export containing both cannot bypass the loader gate.
        exported = [{'field': c['field'], **c['fact'], 'verification': c['verification']} for c in row['checks']]
        db = self.root/'data.db'; make_db(db, {'p1': ({}, [])})
        decisions = self.root/'decisions.json'
        decisions.write_text(json.dumps({'people': [{**self.person, 'approved_facts': exported}]}), encoding='utf-8')
        plan = el.build_plan(decisions, db)
        self.assertEqual(plan['ops'][0]['fields'], {'nationality': 'Malaysian'})
        self.assertEqual(plan['held'][0]['reason'], 'jev_flagged')

    def test_authentication_failure_is_held_without_retry(self):
        scorer = self.evaluator()
        scorer.post.return_value.status_code = 401
        self.assertEqual(self.verify(scorer)['checks'][0]['reason'], 'jev_http_401')
        self.assertEqual(scorer.post.call_count, 1)

    def test_missing_source_is_held_instead_of_disappearing(self):
        self.fact.pop('source_url')
        scorer = self.evaluator()
        row = self.verify(scorer)
        self.assertEqual(len(row['checks']), 1)
        self.assertEqual(row['checks'][0]['reason'], 'source_url_required')
        scorer.post.assert_not_called()

    def test_career_and_appointment_operations_reject_changed_receipts_before_write(self):
        from test_enrichment_load import current_role
        db = self.root/'data.db'
        current = current_role('CEO', 'ORG2', 'Alpha Holdings Berhad')
        make_db(db, {'p1': ({}, [current])})
        facts = [dict(self.fact, field='date_of_appointment', value='2021-01-02', role_title='CEO', company='Alpha Holdings Berhad'),
                 dict(self.fact, field='career_history', role_title='CFO', organization='Maybank', year_from=2010, year_to=2020)]
        for fact in facts:
            fact['verification'] = self.evaluator().evaluate(self.person, fact['field'], fact, fact['quote'])
        path = self.root/'decisions.json'
        path.write_text(json.dumps({'people': [{**self.person, 'approved_facts': facts}]}), encoding='utf-8')
        plan = el.build_plan(path, db)
        self.assertTrue(plan['ops'][0]['start'])
        self.assertTrue(plan['ops'][0]['past_roles'])
        writer = FakeWriter([{'id': 'p1', 'updated': '2026-09-29 01:00:00', 'roles': [current]}])
        plan['ops'][0]['jev_gate']['facts'][0]['value'] = '2022-01-02'
        with self.assertRaisesRegex(ValueError, 'Jev'):
            el.apply_plan(plan, writer)
        self.assertEqual(writer.updates, [])

    def test_automatic_role_score_uses_captured_source_and_holds_low_score(self):
        import test_deterministic_extraction as fixtures
        from talent_ingest.pocketbase import save_snapshot
        from talent_ingest.identity import review
        fixture = fixtures.DeterministicExtraction(); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        attempt = fixture.module.extract(fixture.snapshot(), 'ORG00417')
        snapshot = save_snapshot(fixture.root/'pb', 'https://pb.example', {
            'people': [{'id': 'p1', 'full_name': 'YM Tengku Dato’ Sri Example Person', 'roles': []}],
            'organisations': [], 'deletions': []})
        reconciled = review(attempt['attempt_path'], snapshot)
        evaluator = self.evaluator(.1)
        plan = automated_etl.prepare(reconciled['review_path'], evaluator)
        self.assertEqual(plan['operations'], [])
        self.assertIn('jev_flagged', [x['reason'] for x in plan['held']])
        state = evaluator.post.call_args.kwargs['json']['state']
        original = json.loads(state['source_text'])
        self.assertEqual(original['title'], 'YM Tengku Dato’ Sri Example Person')
        self.assertEqual(original['label'], 'Independent Director')


if __name__ == '__main__':
    unittest.main()
