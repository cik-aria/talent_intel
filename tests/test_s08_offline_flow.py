"""Test the combined offline proposal flow, including additions, future appointments,
title changes, promotions, identity holds and evidence validation."""
from datetime import datetime, timezone, timedelta
import unittest

import requests

from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for
from talent_ingest.artifacts import save_snapshot
from talent_ingest.entity_apply import ROOT
from talent_ingest.entity_resolution import EntityResolver
from talent_ingest.history_updates import plan_history
from talent_ingest.person_updates import plan_person
from talent_ingest.proposal_orchestration import (
    dispatch_payload, stage_history_proposal, stage_person_proposal,
)

ADAPTER = 'synthetic-flow:v1'


class OfflineFlowAcceptance(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(hooks=ROOT / 'pb_hooks/talent_entity_apply.pb.js')
        self.addCleanup(self.pb.close)
        _people, orgs = self.pb.seed(
            [{'name': 'full_name', 'type': 'text'}, {'name': 'roles', 'type': 'json', 'options': {'maxSize': 1000000}}], [])
        migrate(self.pb.client, dry_run=False)
        self.pb.client.request('POST', path_for('entity_write_state'),
                                {'id': 'v2state00000001', 'mode': 'legacy', 'generation': 0})
        # Synthetic second company is part of pre-cutover setup. Do not reopen
        # legacy REST after a v2 writer has been activated for this test.
        self.second_company = self.pb.client.request('POST', path_for('organisations'),
                                                     {'org_id': 'SECOND', 'name': 'Second synthetic company'})
        self.company = orgs[0]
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
        self.resolver = EntityResolver(self.registry, observers={ADAPTER: lambda e, s, c, o: True})
        self.certifiers = {ADAPTER: lambda e, s, c, o, p=None: True}
        self.now = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.pb.client.request('PATCH', path_for('entity_write_state', 'v2state00000001'),
                                {'mode': 'v2_rehearsal'})
        self._purpose = 0

    def _endpoint(self, allowed_facts):
        self._purpose += 1
        return self.registry.register_endpoint(
            company=self.company['id'], url='https://example.org/step' + str(self._purpose),
            purpose='step' + str(self._purpose), allowed_facts=allowed_facts, adapter_version=ADAPTER)

    def source(self, allowed_facts, text):
        endpoint = self._endpoint(allowed_facts)
        manifest = save_snapshot(self.registry.root, company=self.company['name'], org_id=self.company['org_id'],
                                  website='https://example.org',
                                  pages=[{'url': endpoint['url'], 'content': text, 'fetched_at': self.now.isoformat()}],
                                  failures=[])
        return self.registry.import_capture(endpoint['id'], manifest, now=self.now)

    def ref(self, source, text):
        return {'source': source['id'], 'quote': text, 'quote_start': 0, 'quote_end': len(text)}

    def apply(self, plan):
        r = requests.post(self.pb.url + '/api/talent/v2/apply', headers=self.headers,
                           json=dispatch_payload(plan), timeout=15)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def roles(self, person_id):
        return {role['role_title']: role for role in self.registry.get('people', person_id)['roles']}

    def test_offline_flow_addition_through_correction_and_idempotent_reapply(self):
        today = self.now.date()
        t30, t25, t20, t15, t10, t8, t5 = (today - timedelta(days=n) for n in (30, 25, 20, 15, 10, 8, 5))

        # --- 1. Addition: a brand new person, resolved with zero candidates/contradictions. ---
        text = 'Alice Wong joins as Director. Full profile: https://example.org/alice'
        source = self.source(['full_name'], text)
        observation = {'entity_type': 'person', 'name_raw': 'Alice Wong', 'context_company': self.company['id'],
                       'role_title': '', 'registration_number': '', 'jurisdiction': '',
                       'profile_url': 'https://example.org/alice', 'evidence': [self.ref(source, text)]}
        proposal = plan_person(self.resolver, observation, {'full_name': 'Alice Wong'},
                                {'full_name': self.ref(source, text)}, now=self.now)
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('create_person', proposal['operation']['operation'])
        plan = stage_person_proposal(self.registry, self.resolver, proposal, actor=self.actor['id'],
                                      now=self.now, certifiers=self.certifiers)
        alice = self.apply(plan)['target_id']

        # --- 2. Current appointment as Director, starting 30 days ago. ---
        text = 'Alice Wong appointed Director 30 days ago.'
        source = self.source(['person', 'company', 'role_title', 'role_title_raw', 'appointment_status',
                               'start_year', 'start_month', 'start_day', 'start_precision'], text)
        obs = {'event': 'appointment', 'person': alice, 'company': self.company['id'], 'role_title': 'Director',
              'effective_date': t30.isoformat(), 'episode_id': '', 'evidence': [self.ref(source, text)]}
        proposal = plan_history(obs, [], as_of=t30)
        self.assertEqual('create_history', proposal['operation']['operation'])
        self.assertEqual('current', proposal['operation']['fields']['appointment_status'])
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        director_id = self.apply(plan)['target_id']
        self.assertTrue(self.roles(alice)['Director']['is_current'])

        # --- 3. A concurrent FUTURE appointment as Chairman, observed (as of 25 days ago) as
        # starting on day -20, i.e. 5 days after that observation - genuinely future at the time
        # it was proposed, and a distinct board seat held alongside Director. ---
        text = 'Alice Wong will become Chairman in five days, remaining Director concurrently.'
        source = self.source(['person', 'company', 'role_title', 'role_title_raw', 'appointment_status',
                               'start_year', 'start_month', 'start_day', 'start_precision', 'concurrent'], text)
        director_row = self.registry.get('person_history', director_id)
        obs = {'event': 'appointment', 'person': alice, 'company': self.company['id'], 'role_title': 'Chairman',
              'effective_date': t20.isoformat(), 'episode_id': '', 'evidence': [self.ref(source, text)],
              'concurrent': True}
        proposal = plan_history(obs, [director_row], as_of=t25)
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('future', proposal['operation']['fields']['appointment_status'])
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        chairman_id = self.apply(plan)['target_id']
        self.assertFalse(self.roles(alice)['Chairman']['is_current'])

        # --- 4. As of 15 days ago, day -20 has arrived: the Chairman appointment is confirmed. ---
        text = 'Alice Wong is now confirmed as Chairman.'
        source = self.source(['appointment_status'], text)
        chairman_row = self.registry.get('person_history', chairman_id)
        obs = {'event': 'appointment', 'person': alice, 'company': self.company['id'], 'role_title': 'Chairman',
              'effective_date': t20.isoformat(), 'episode_id': chairman_id,
              'expected_revision': chairman_row['revision'], 'evidence': [self.ref(source, text)]}
        proposal = plan_history(obs, [chairman_row], as_of=t15)
        self.assertEqual('confirm_appointment', proposal['operation']['operation'])
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        self.apply(plan)
        self.assertTrue(self.roles(alice)['Chairman']['is_current'])

        # --- 5. Title correction: "Director" was actually "Managing Director" all along. ---
        text = 'Correction: Alice Wong holds the title Managing Director, not Director.'
        source = self.source(['role_title', 'role_title_raw', 'start_year', 'start_month', 'start_day', 'start_precision'], text)
        director_row = self.registry.get('person_history', director_id)
        obs = {'event': 'correction', 'person': alice, 'company': self.company['id'], 'role_title': 'Managing Director',
              'effective_date': t30.isoformat(), 'episode_id': director_id,
              'expected_revision': director_row['revision'], 'evidence': [self.ref(source, text)]}
        correction_proposal = plan_history(obs, [director_row], as_of=today)
        self.assertEqual('update_history', correction_proposal['operation']['operation'])
        correction_plan = stage_history_proposal(self.registry, correction_proposal, actor=self.actor['id'],
                                                  now=self.now, certifiers=self.certifiers)
        self.apply(correction_plan)
        self.assertIn('Managing Director', self.roles(alice))
        self.assertNotIn('Director', self.roles(alice))
        roles_after_correction = self.roles(alice)

        # --- 5b. Idempotent re-dispatch: replaying the SAME already-sealed plan (e.g. after a
        # lost response) must not duplicate the write or create a second audit row. This is
        # distinct from re-staging: entity_apply_audit's own operation_key/payload_hash lookup
        # short-circuits before any revision check, so it succeeds even though the record's
        # revision has since moved past what the plan's expected_revision captured. Re-staging
        # the same proposal fresh (calling stage_history_proposal again) would instead be
        # rejected as stale here, since restaging always re-validates against the CURRENT
        # target - that is the correct behaviour for a fresh staging attempt, not this replay. ---
        before_audit = len(self.pb.client.records('entity_apply_audit'))
        r = requests.post(self.pb.url + '/api/talent/v2/apply', headers=self.headers,
                           json=dispatch_payload(correction_plan), timeout=15)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual('already_applied', r.json()['outcome'])
        self.assertEqual(before_audit, len(self.pb.client.records('entity_apply_audit')))
        self.assertEqual(roles_after_correction, self.roles(alice))  # unchanged by the idempotent replay

        # --- 6. Promotion: explicit departure from Managing Director 10 days ago, then a new
        # CEO appointment 8 days ago (while remaining Chairman concurrently). ---
        text = 'Alice Wong stepped down as Managing Director 10 days ago to become CEO.'
        source = self.source(['appointment_status', 'end_year', 'end_month', 'end_day', 'end_precision'], text)
        director_row = self.registry.get('person_history', director_id)
        obs = {'event': 'departure', 'person': alice, 'company': self.company['id'], 'role_title': 'Managing Director',
              'effective_date': t10.isoformat(), 'episode_id': director_id,
              'expected_revision': director_row['revision'], 'evidence': [self.ref(source, text)]}
        proposal = plan_history(obs, [director_row], as_of=t5)
        self.assertEqual('end_history', proposal['operation']['operation'])
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        self.apply(plan)
        self.assertFalse(self.roles(alice)['Managing Director']['is_current'])

        text = 'Alice Wong was appointed CEO 8 days ago, remaining Chairman.'
        source = self.source(['person', 'company', 'role_title', 'role_title_raw', 'appointment_status',
                               'start_year', 'start_month', 'start_day', 'start_precision', 'concurrent'], text)
        director_row = self.registry.get('person_history', director_id)  # refetch: now 'ended'
        chairman_row = self.registry.get('person_history', chairman_id)
        obs = {'event': 'appointment', 'person': alice, 'company': self.company['id'], 'role_title': 'CEO',
              'effective_date': t8.isoformat(), 'episode_id': '', 'evidence': [self.ref(source, text)],
              'concurrent': True}
        proposal = plan_history(obs, [director_row, chairman_row], as_of=t5)
        self.assertEqual('proposed', proposal['outcome'])
        self.assertEqual('create_history', proposal['operation']['operation'])
        self.assertEqual('current', proposal['operation']['fields']['appointment_status'])
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        self.apply(plan)
        final_roles = self.roles(alice)
        self.assertTrue(final_roles['CEO']['is_current'])
        self.assertTrue(final_roles['Chairman']['is_current'])
        self.assertFalse(final_roles['Managing Director']['is_current'])

        # Same resolved person joins another company; preserve all prior episodes and ID.
        prior_histories = self.pb.client.records('person_history')
        self.company = self.second_company
        text = 'Alice Wong joins a second company as Director while retaining her other appointments.'
        source = self.source(['person','company','role_title','role_title_raw','appointment_status','start_year','start_month','start_day','start_precision'], text)
        obs = {'event':'appointment','person':alice,'company':self.company['id'],'role_title':'Director',
               'effective_date':t5.isoformat(),'episode_id':'','evidence':[self.ref(source,text)]}
        proposal = plan_history(obs, prior_histories, as_of=t5)
        plan = stage_history_proposal(self.registry, proposal, actor=self.actor['id'], now=self.now, certifiers=self.certifiers)
        joined = self.apply(plan)
        self.assertEqual('applied', joined['outcome'])
        self.assertEqual('already_applied', self.apply(plan)['outcome'])
        joined_history = self.registry.get('person_history', joined['target_id'])
        self.assertEqual(alice, joined_history['person'])
        self.assertTrue(all(h in self.pb.client.records('person_history') for h in prior_histories))
        self.assertEqual(1, len(self.pb.client.records('people')))

        # --- 7. Same-name candidate: a second "Alice Wong" observation with no distinguishing
        # identifier is genuinely ambiguous and must hold, never silently matched or duplicated. ---
        text = 'Alice Wong (unrelated context) mentioned in passing.'
        source = self.source(['full_name'], text)
        ambiguous = {'entity_type': 'person', 'name_raw': 'Alice Wong', 'context_company': self.company['id'],
                    'role_title': '', 'registration_number': '', 'jurisdiction': '', 'profile_url': '',
                    'evidence': [self.ref(source, text)]}
        held = plan_person(self.resolver, ambiguous, {'full_name': 'Alice Wong'}, {'full_name': self.ref(source, text)}, now=self.now)
        self.assertEqual('held', held['outcome'])
        self.assertEqual('identity_unresolved', held['reason'])
        self.assertEqual(1, len(self.pb.client.records('people')))


if __name__ == '__main__':
    unittest.main()
