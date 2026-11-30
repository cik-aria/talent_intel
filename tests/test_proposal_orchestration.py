"""Test proposal orchestration against disposable PocketBase databases.

Synthetic certifiers check exact strings. These tests cover proposal, proof,
plan, write and projection wiring; they do not certify real source extraction."""
from datetime import date, datetime, timezone, timedelta
import json
import unittest
from uuid import uuid4

import requests

from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for
from talent_ingest.artifacts import save_snapshot
from talent_ingest.entity_apply import ROOT
from talent_ingest.entity_resolution import EntityResolver
from talent_ingest.history_updates import plan_history
from talent_ingest.person_updates import plan_person
from talent_ingest.risk_records import plan_risk
from talent_ingest.proposal_orchestration import (
    OrchestrationError, dispatch_payload, operation_key,
    stage_history_proposal, stage_person_proposal, stage_risk_proposal,
)


class ProposalOrchestrationIntegration(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(hooks=ROOT / 'pb_hooks/talent_entity_apply.pb.js')
        self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed(
            [{'name': 'full_name', 'type': 'text'}, {'name': 'roles', 'type': 'json', 'options': {'maxSize': 1000000}}],
            [{'full_name': 'Jane Tan', 'roles': []}])
        migrate(self.pb.client, dry_run=False)
        self.person, self.company = people[0], orgs[0]
        self.pb.client.request('POST', '/api/collections', {
            'name': 'pipeline_services', 'type': 'auth',
            'schema': [{'name': 'enabled', 'type': 'bool'}],
            'options': {'allowEmailAuth': True, 'allowUsernameAuth': False, 'minPasswordLength': 8},
            'listRule': None, 'viewRule': None, 'createRule': None, 'updateRule': None, 'deleteRule': None})
        self.actor = self.pb.client.request(
            'POST', path_for('pipeline_services'),
            {'email': 'service@example.org', 'password': 'Fixture-Service-123',
             'passwordConfirm': 'Fixture-Service-123', 'enabled': True})
        auth = requests.post(self.pb.url + '/api/collections/pipeline_services/auth-with-password',
                              json={'identity': 'service@example.org', 'password': 'Fixture-Service-123'}, timeout=5)
        auth.raise_for_status()
        self.headers = {'Authorization': 'Bearer ' + auth.json()['token']}
        self.registry = SourceRegistry(self.pb.client, self.pb.root / 'captures')
        self.now = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.pb.client.request('POST', path_for('entity_write_state'),
                                {'id': 'v2state00000001', 'mode': 'v2_rehearsal', 'generation': 0})

    def endpoint(self, allowed_facts, purpose='board'):
        return self.registry.register_endpoint(
            company=self.company['id'], url='https://example.org/' + purpose, purpose=purpose,
            allowed_facts=allowed_facts, adapter_version='synthetic-orch:v1')

    def capture(self, endpoint, text, *, observed=None):
        observed = observed or self.now
        manifest = save_snapshot(self.registry.root, company=self.company['name'], org_id=self.company['org_id'],
                                  website='https://example.org',
                                  pages=[{'url': endpoint['url'], 'content': text, 'fetched_at': observed.isoformat()}],
                                  failures=[])
        return self.registry.import_capture(endpoint['id'], manifest, now=self.now)

    def evidence(self, source, text, quote):
        start = text.index(quote)
        return {'source': source['id'], 'quote': quote, 'quote_start': start, 'quote_end': start + len(quote)}

    def certifier(self, text, expect_operation=None):
        def check(endpoint, source, content, operation, field=None):
            return content == text
        return check

    def apply(self, plan):
        return requests.post(self.pb.url + '/api/talent/v2/apply', headers=self.headers,
                              json=dispatch_payload(plan), timeout=15)

    # ---- history proposals ----

    def create_initial_history(self):
        text = 'Jane Tan appointed Director of Example Company on 1 January 2020.'
        endpoint = self.endpoint(['person', 'company', 'role_title', 'role_title_raw', 'appointment_status',
                                   'start_year', 'start_month', 'start_day', 'start_precision'], purpose='history')
        source = self.capture(endpoint, text)
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        from talent_ingest.entity_apply import stage_operation
        fields = {'person': self.person['id'], 'company': self.company['id'], 'role_title': 'Director',
                  'role_title_raw': 'Director', 'appointment_status': 'current',
                  'start_year': 2020, 'start_month': 1, 'start_day': 1, 'start_precision': 'day'}
        op = {'version': 'entity-apply:v1', 'operation': 'create_history', 'target': '', 'expected_revision': 0, 'fields': fields}
        proofs = {f: self.evidence(source, text, 'Jane Tan appointed Director') if f in
                  ('person', 'company', 'role_title', 'role_title_raw', 'appointment_status') else
                  self.evidence(source, text, '1 January 2020') for f in fields}
        plan = stage_operation(self.registry, op, proofs, actor=self.actor['id'], operation_key=uuid4().hex,
                                now=self.now, certifiers=certifiers)
        r = requests.post(self.pb.url + '/api/talent/v2/apply', headers=self.headers, json=dispatch_payload(plan), timeout=15)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()['target_id'], text, endpoint

    def test_history_correction_proposal_orchestrated_and_dispatched_updates_projection(self):
        history_id, _prior_text, _endpoint = self.create_initial_history()
        text = 'Correction: Jane Tan is now Chairman, effective 1 June 2019.'
        endpoint = self.endpoint(['role_title', 'role_title_raw', 'start_year', 'start_month', 'start_day',
                                   'start_precision'], purpose='correction')
        source = self.capture(endpoint, text)
        row = self.registry.get('person_history', history_id)
        observation = {'event': 'correction', 'person': self.person['id'], 'company': self.company['id'],
                       'role_title': 'Chairman', 'effective_date': '2019-06-01',
                       'episode_id': history_id, 'expected_revision': row['revision'],
                       'evidence': [self.evidence(source, text, 'Jane Tan is now Chairman, effective 1 June 2019')]}
        proposal = plan_history(observation, [row], as_of=date(2026, 9, 21))
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('update_history', proposal['operation']['operation'])
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        role = self.registry.get('people', self.person['id'])['roles'][0]
        self.assertEqual((role['role_title'], role['start_year'], role['start_month'], role['start_day']),
                          ('Chairman', 2019, 6, 1))

    def test_year_precision_appointment_proposal_applies_with_no_fabricated_month_or_day(self):
        # The two things advisor flagged to verify against the real writer, not just assume:
        # validate_operation's date-part loop must accept omitted start_month/start_day, and
        # validate_schema_fields' partial-date rules (day-requires-month-requires-year,
        # precision-requires-year) must actually pass a year-precision create on real PocketBase.
        text = 'Jane Tan appointed Vice Chairman in 2020, exact date not stated.'
        endpoint = self.endpoint(['person', 'company', 'role_title', 'role_title_raw',
                                   'appointment_status', 'start_year', 'start_precision'], purpose='yearonly')
        source = self.capture(endpoint, text)
        observation = {'event': 'appointment', 'person': self.person['id'], 'company': self.company['id'],
                       'role_title': 'Vice Chairman', 'effective_date': '2020', 'episode_id': '',
                       'evidence': [self.evidence(source, text, 'Jane Tan appointed Vice Chairman in 2020')]}
        proposal = plan_history(observation, [], as_of=date(2026, 9, 21))
        self.assertEqual('proposed', proposal['outcome'])
        fields = proposal['operation']['fields']
        self.assertEqual('year', fields['start_precision'])
        self.assertNotIn('start_month', fields)
        self.assertNotIn('start_day', fields)
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        role = self.registry.get('people', self.person['id'])['roles'][0]
        self.assertEqual((role['role_title'], role['start_year'], role['start_precision']),
                          ('Vice Chairman', 2020, 'year'))
        self.assertIn(role['start_month'], (0, None))
        self.assertIn(role['start_day'], (0, None))
        self.assertTrue(role['is_current'])

    def test_reorchestrating_identical_proposal_reuses_operation_key_and_dispatch_is_idempotent(self):
        history_id, _prior_text, _endpoint = self.create_initial_history()
        text = 'Correction: Jane Tan is now Chairman, effective 1 June 2019.'
        endpoint = self.endpoint(['role_title', 'role_title_raw', 'start_year', 'start_month', 'start_day',
                                   'start_precision'], purpose='correction2')
        source = self.capture(endpoint, text)
        row = self.registry.get('person_history', history_id)
        observation = {'event': 'correction', 'person': self.person['id'], 'company': self.company['id'],
                       'role_title': 'Chairman', 'effective_date': '2019-06-01',
                       'episode_id': history_id, 'expected_revision': row['revision'],
                       'evidence': [self.evidence(source, text, 'Jane Tan is now Chairman, effective 1 June 2019')]}
        proposal = plan_history(observation, [row], as_of=date(2026, 9, 21))
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        first_plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        second_plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        self.assertEqual(json.loads(first_plan['payload_json'])['operation_key'],
                          json.loads(second_plan['payload_json'])['operation_key'])
        self.assertEqual(operation_key(proposal['operation']), json.loads(first_plan['payload_json'])['operation_key'])
        # create_initial_history() already applied one operation (its own audit row); the
        # baseline captures that so this assertion is about the correction only, not the total.
        before = len(self.pb.client.records('entity_apply_audit'))
        first = self.apply(first_plan)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual('applied', first.json()['outcome'])
        second = self.apply(second_plan)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual('already_applied', second.json()['outcome'])
        self.assertEqual(len(self.pb.client.records('entity_apply_audit')), before + 1)

    def test_history_proposal_with_more_than_one_evidence_reference_refused(self):
        history_id, _prior_text, _endpoint = self.create_initial_history()
        row = self.registry.get('person_history', history_id)
        proposal = {'certification': 'pending', 'database_update': 'not_applied', 'outcome': 'proposed',
                    'operation': {'version': 'entity-apply:v1', 'operation': 'update_history', 'target': history_id,
                                  'expected_revision': row['revision'], 'fields': {'role_title': 'Chairman'}},
                    'evidence': [{'source': 'aaaaaaaaaaaaaaa', 'quote': 'x', 'quote_start': 0, 'quote_end': 1},
                                 {'source': 'bbbbbbbbbbbbbbb', 'quote': 'y', 'quote_start': 0, 'quote_end': 1}]}
        with self.assertRaises(OrchestrationError):
            stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers={})

    def test_held_or_non_proposed_outcome_is_refused(self):
        held = {'outcome': 'held', 'reason': 'evidence_required'}
        with self.assertRaises(OrchestrationError):
            stage_history_proposal(self.registry, held, actor=self.actor['id'], now=self.now, certifiers={})
        existing = {'outcome': 'existing', 'episode_id': 'history00000001'}
        with self.assertRaises(OrchestrationError):
            stage_history_proposal(self.registry, existing, actor=self.actor['id'], now=self.now, certifiers={})

    def test_concurrent_appointment_proposal_orchestrated_creates_second_role_without_ending_first(self):
        history_id, _prior_text, _endpoint = self.create_initial_history()
        first_row = self.registry.get('person_history', history_id)
        self.assertEqual('current', first_row['appointment_status'])
        text = 'Jane Tan also joins the Board of Example Company as a Board Member on 15 March 2020.'
        endpoint = self.endpoint(['person', 'company', 'role_title', 'role_title_raw', 'appointment_status',
                                   'start_year', 'start_month', 'start_day', 'start_precision', 'concurrent'],
                                  purpose='concurrent')
        source = self.capture(endpoint, text)
        observation = {'event': 'appointment', 'person': self.person['id'], 'company': self.company['id'],
                       'role_title': 'Board Member', 'effective_date': '2020-03-15', 'episode_id': '',
                       'evidence': [self.evidence(source, text, 'Jane Tan also joins the Board of Example Company')],
                       'concurrent': True}
        proposal = plan_history(observation, [first_row], as_of=date(2026, 9, 21))
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('create_history', proposal['operation']['operation'])
        self.assertEqual('true', proposal['operation']['fields']['concurrent'])
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        roles = self.registry.get('people', self.person['id'])['roles']
        self.assertEqual(2, len(roles))
        self.assertEqual({'Director', 'Board Member'}, {role['role_title'] for role in roles})
        self.assertTrue(all(role['is_current'] for role in roles))
        # The pre-existing Director episode is untouched, never ended or overwritten.
        self.assertEqual(self.registry.get('person_history', history_id)['role_title'], 'Director')
        self.assertEqual(self.registry.get('person_history', history_id)['revision'], first_row['revision'])

    # ---- person proposals ----

    def test_person_new_candidate_proposal_persists_identity_and_creates_person(self):
        text = 'John New joins Example Company. Full profile: https://example.org/john'
        endpoint = self.endpoint(['full_name'], purpose='people')
        source = self.capture(endpoint, text)
        observation = {'entity_type': 'person', 'name_raw': 'John New', 'context_company': self.company['id'],
                       'role_title': '', 'registration_number': '', 'jurisdiction': '',
                       'profile_url': 'https://example.org/john',
                       'evidence': [self.evidence(source, text, 'John New joins Example Company')]}
        observer = lambda e, s, c, o: c == text
        resolver = EntityResolver(self.registry, observers={'synthetic-orch:v1': observer})
        fields = {'full_name': 'John New'}
        proofs = {'full_name': self.evidence(source, text, 'John New joins Example Company')}
        proposal = plan_person(resolver, observation, fields, proofs, now=self.now)
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('create_person', proposal['operation']['operation'])
        self.assertTrue(proposal['identity_persistence_required'])
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_person_proposal(self.registry, resolver, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        created = self.registry.get('people', r.json()['target_id'])
        self.assertEqual(created['full_name'], 'John New')
        # Two identity_resolutions rows are expected: the resolver's own 'new_candidate'
        # decision that stage_person_proposal persisted, plus the transaction hook's own
        # 'transactional_create'/'matched' record of the actual write (see
        # talent_entity_apply.pb.js) - orchestration persists the first, never the second.
        resolutions = self.pb.client.records('identity_resolutions')
        self.assertEqual(len(resolutions), 2)
        self.assertEqual({'deterministic', 'transactional_create'}, {r['method'] for r in resolutions})
        self.assertTrue(any(a['alias_type'] == 'verified_external_identifier'
                             for a in self.pb.client.records('entity_aliases')))

    def test_person_proposal_missing_proofs_for_a_field_is_refused(self):
        proposal = {'outcome': 'proposed',
                    'operation': {'version': 'entity-apply:v1', 'operation': 'update_person',
                                  'target': self.person['id'], 'expected_revision': 0,
                                  'fields': {'full_name': 'Jane Tan Updated'}},
                    'proofs': {}}
        with self.assertRaises(OrchestrationError):
            stage_person_proposal(self.registry, None, proposal, actor=self.actor['id'], now=self.now, certifiers={})

    # ---- risk proposals ----

    def create_initial_allegation(self):
        text = 'An anonymous complaint alleges Jane Tan mismanaged company funds.'
        endpoint = self.endpoint(['person', 'company', 'category', 'summary', 'case_status'], purpose='risk')
        source = self.capture(endpoint, text)
        observation = {'case_status': 'alleged', 'person': self.person['id'], 'company': self.company['id'],
                       'category': 'governance', 'summary': 'Anonymous complaint alleges fund mismanagement.',
                       'case_id': '', 'evidence': [self.evidence(source, text, 'An anonymous complaint alleges')]}
        proposal = plan_risk(observation, [], as_of=date(2026, 9, 21))
        self.assertEqual('proposed', proposal['outcome'])
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_risk_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        case = self.registry.get('risk_records', r.json()['target_id'])
        self.assertEqual(case['case_status'], 'alleged')
        self.assertEqual(case['category'], 'governance')
        return case['id']

    def test_new_allegation_proposal_orchestrated_and_dispatched_creates_case(self):
        self.create_initial_allegation()

    def test_explicit_transition_proposal_orchestrated_advances_case_status(self):
        case_id = self.create_initial_allegation()
        text = 'An internal review has begun investigating the allegation against Jane Tan.'
        endpoint = self.endpoint(['person', 'company', 'category', 'summary', 'case_status'], purpose='riskinvestigate')
        source = self.capture(endpoint, text)
        case = self.registry.get('risk_records', case_id)
        observation = {'case_status': 'investigating', 'person': self.person['id'], 'company': self.company['id'],
                       'category': 'governance', 'summary': 'Internal review opened to investigate the allegation.',
                       'case_id': case_id, 'expected_revision': case['revision'],
                       'evidence': [self.evidence(source, text, 'An internal review has begun investigating')]}
        proposal = plan_risk(observation, [case], as_of=date(2026, 9, 21))
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('record_risk', proposal['operation']['operation'])
        self.assertEqual(case_id, proposal['operation']['target'])
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_risk_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        r = self.apply(plan)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('applied', r.json()['outcome'])
        updated = self.registry.get('risk_records', case_id)
        self.assertEqual(updated['case_status'], 'investigating')
        self.assertEqual(updated['revision'], case['revision'] + 1)

    def test_reorchestrating_identical_risk_proposal_is_idempotent(self):
        case_id = self.create_initial_allegation()
        text = 'An internal review has begun investigating the allegation, second capture.'
        endpoint = self.endpoint(['person', 'company', 'category', 'summary', 'case_status'], purpose='riskreplay')
        source = self.capture(endpoint, text)
        case = self.registry.get('risk_records', case_id)
        observation = {'case_status': 'investigating', 'person': self.person['id'], 'company': self.company['id'],
                       'category': 'governance', 'summary': 'Internal review opened.',
                       'case_id': case_id, 'expected_revision': case['revision'],
                       'evidence': [self.evidence(source, text, 'An internal review has begun investigating')]}
        proposal = plan_risk(observation, [case], as_of=date(2026, 9, 21))
        certifiers = {'synthetic-orch:v1': lambda e, s, c, o, p=None: c == text}
        plan = stage_risk_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=certifiers)
        before = len(self.pb.client.records('entity_apply_audit'))
        first = self.apply(plan)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual('applied', first.json()['outcome'])
        second = self.apply(plan)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual('already_applied', second.json()['outcome'])
        self.assertEqual(before + 1, len(self.pb.client.records('entity_apply_audit')))

    def test_direct_finding_transition_without_investigation_is_refused_before_dispatch(self):
        case_id = self.create_initial_allegation()
        case = self.registry.get('risk_records', case_id)
        observation = {'case_status': 'resolved', 'person': self.person['id'], 'company': self.company['id'],
                       'category': 'governance', 'summary': 'Attempting to skip straight to resolved.',
                       'case_id': case_id, 'expected_revision': case['revision'],
                       'evidence': [{'source': 'a' * 15, 'quote': 'x', 'quote_start': 0, 'quote_end': 1}]}
        proposal = plan_risk(observation, [case], as_of=date(2026, 9, 21))
        self.assertEqual('held', proposal['outcome'])
        self.assertEqual('unsupported_case_status_transition', proposal['reason'])


if __name__ == '__main__':
    unittest.main()
