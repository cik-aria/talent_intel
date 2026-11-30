"""Legacy proposal approval against a disposable PocketBase database."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import requests

from scripts.talent_agent import TalentClient
from tests.relational_fixture import DEFAULT_BINARY, Fixture

ROOT = Path(__file__).resolve().parents[1]


class ProposalClientTests(unittest.TestCase):
    def test_approval_uses_one_guarded_request(self):
        client = TalentClient('http://127.0.0.1:8090')
        proposal = {'id': 'proposal0000001', 'status': 'pending', 'slug': 'person',
                    'updated': 'baseline', 'changes': {'full_name': {'old': 'Before', 'new': 'After'}}}
        response = Mock()
        response.json.return_value = {'outcome': 'applied'}
        with patch.object(client, '_proposal', return_value=proposal), \
             patch.object(client, 'get', return_value={'id': 'person000000001'}), \
             patch('scripts.talent_agent.requests.post', return_value=response) as post, \
             patch('scripts.talent_agent.requests.patch', return_value=response) as raw_patch:
            client.approve(proposal['id'])
        raw_patch.assert_not_called()
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], client.url + '/api/talent/proposals/approve')
        self.assertEqual(post.call_args.kwargs['json']['expected_changes'], proposal['changes'])


@unittest.skipUnless(Path(os.getenv('TALENT_RELATIONAL_PB_BINARY', str(DEFAULT_BINARY))).is_file(),
                     'PocketBase 0.22.14 fixture binary required')
class ProposalApprovalTests(unittest.TestCase):
    def setUp(self):
        hook = ROOT / 'pb_hooks/talent_proposals.pb.js'
        self.fixture = Fixture(hooks=hook if hook.exists() else None)
        self.addCleanup(self.fixture.close)
        self.client = self.fixture.client
        fields = [{'name': name, 'type': kind} for name, kind in [
            ('slug', 'text'), ('full_name', 'text'), ('revision', 'number'),
            ('is_manually_edited', 'bool'), ('last_manual_edit', 'date'), ('last_manual_edit_by', 'text')]]
        self.person = self.fixture.seed(fields, [{'slug': 'person', 'full_name': 'Before'}])[0][0]
        self.client.request('POST', '/api/collections', {'name': 'talent_proposals', 'type': 'base',
            'schema': [{'name': name, 'type': kind, **({'options': {'maxSize': 200000}} if kind == 'json' else {})} for name, kind in [
                ('slug', 'text'), ('changes', 'json'), ('status', 'text'),
                ('reviewed_by', 'text'), ('reviewed_at', 'date'), ('review_note', 'text')]]})
        self.proposal = self.new_proposal()

    def new_proposal(self):
        return self.client.request('POST', '/api/collections/talent_proposals/records', {
            'slug': 'person', 'status': 'pending', 'changes': {'full_name': {'old': 'Before', 'new': 'After'}}})

    def live(self, collection, record):
        return self.client.request('GET', f'/api/collections/{collection}/records/{record["id"]}')

    def approve(self, proposal=None, token=None):
        proposal = proposal or self.proposal
        return requests.post(self.fixture.url + '/api/talent/proposals/approve', json={
            'proposal_id': proposal['id'], 'expected_updated': proposal['updated'],
            'expected_slug': proposal['slug'], 'expected_changes': proposal['changes'], 'reviewer': 'Reviewer'},
            headers={'Authorization': self.fixture.token if token is None else token}, timeout=15)

    def test_approval_updates_person_and_closes_proposal_once(self):
        response = self.approve()
        self.assertEqual(response.status_code, 200, response.text)
        person = self.live('people', self.person)
        self.assertEqual(person['full_name'], 'After')
        self.assertEqual(person['revision'], 1)
        self.assertTrue(person['is_manually_edited'])
        proposal = self.live('talent_proposals', self.proposal)
        self.assertEqual(proposal['status'], 'approved')
        self.assertTrue(proposal['reviewed_by'].startswith('admins:'))
        self.assertEqual(self.approve().status_code, 409)
        self.assertEqual(self.live('people', self.person), person)

    def test_stale_person_leaves_proposal_pending(self):
        self.client.request('PATCH', '/api/collections/people/records/' + self.person['id'], {'full_name': 'New correction'})
        response = self.approve()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.live('people', self.person)['full_name'], 'New correction')
        self.assertEqual(self.live('talent_proposals', self.proposal)['status'], 'pending')

    def test_changed_proposal_is_not_approved(self):
        self.client.request('PATCH', '/api/collections/talent_proposals/records/' + self.proposal['id'],
                            {'changes': {'full_name': {'old': 'Before', 'new': 'Substituted'}}})
        self.assertEqual(self.approve().status_code, 409)
        self.assertEqual(self.live('people', self.person)['full_name'], 'Before')

    def test_concurrent_proposals_cannot_overwrite_each_other(self):
        other = self.new_proposal()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.approve, [self.proposal, other]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assertEqual(self.live('people', self.person)['revision'], 1)

    def test_unauthenticated_request_is_denied(self):
        self.assertEqual(self.approve(token='').status_code, 401)

    def test_named_admin_required_and_demotion_takes_effect(self):
        collection = self.client.request('GET', '/api/collections/users')
        self.client.request('PATCH', '/api/collections/users', {
            'schema': collection['schema'] + [{'name': 'role', 'type': 'text'}]})
        password = 'Synthetic9_proposal_test!'
        user = self.client.request('POST', '/api/collections/users/records', {
            'email': 'reviewer@example.test', 'password': password, 'passwordConfirm': password, 'role': 'user'})
        response = requests.post(self.fixture.url + '/api/collections/users/auth-with-password',
                                 json={'identity': user['email'], 'password': password}, timeout=10)
        response.raise_for_status()
        token = response.json()['token']
        self.assertEqual(self.approve(token=token).status_code, 403)
        user_path = '/api/collections/users/records/' + user['id']
        self.client.request('PATCH', user_path, {'role': 'admin'})
        self.assertEqual(self.approve(token=token).status_code, 200)
        self.assertEqual(self.live('talent_proposals', self.proposal)['reviewed_by'], 'users:' + user['id'])
        self.client.request('PATCH', user_path, {'role': 'user'})
        self.assertEqual(self.approve(self.new_proposal(), token=token).status_code, 403)

    def test_structural_fields_and_malformed_changes_are_rejected(self):
        for changes in ({'slug': {'old': 'person', 'new': 'other'}},
                        {'full_name': {'new': 'After'}}, {}):
            proposal = self.client.request('PATCH', '/api/collections/talent_proposals/records/' + self.proposal['id'],
                                           {'changes': changes})
            self.assertEqual(self.approve(proposal).status_code, 400)
        self.assertEqual(self.live('people', self.person)['full_name'], 'Before')

    def test_frozen_and_v2_modes_block_legacy_approval(self):
        self.client.request('POST', '/api/collections', {'name': 'entity_write_state', 'type': 'base',
            'schema': [{'name': 'mode', 'type': 'text'}]})
        self.client.request('POST', '/api/collections/entity_write_state/records',
                            {'id': 'v2state00000001', 'mode': 'frozen'})
        for mode in ['frozen', 'v2']:
            self.client.request('PATCH', '/api/collections/entity_write_state/records/v2state00000001', {'mode': mode})
            self.assertEqual(self.approve().status_code, 409)
        self.assertEqual(self.live('people', self.person)['full_name'], 'Before')

    def test_failure_to_close_proposal_rolls_back_person(self):
        # Force the second save to fail at the database boundary.
        import sqlite3
        self.fixture.close()
        with sqlite3.connect(self.fixture.data / 'data.db') as db:
            db.execute("CREATE TRIGGER reject_approval BEFORE UPDATE ON talent_proposals "
                       "WHEN NEW.status = 'approved' BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
        self.fixture.start()
        self.client = self.fixture.client
        self.assertEqual(self.approve().status_code, 400)
        self.assertEqual(self.live('people', self.person)['full_name'], 'Before')
        self.assertEqual(self.live('people', self.person)['revision'], 0)
        self.assertEqual(self.live('talent_proposals', self.proposal)['status'], 'pending')
