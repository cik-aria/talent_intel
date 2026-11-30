"""Real, disposable PocketBase CAS regression tests; no production access."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
import requests

from relational_fixture import Fixture
from talent_ingest.monthly_load import Writer

ROOT = Path(__file__).resolve().parents[1]
ROUTE = '/api/talent/monthly-record'


class MonthlyWriterTests(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(hooks=ROOT/'pb_hooks/talent_role_apply.pb.js')
        self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed([{'name': 'full_name', 'type': 'text'},
            {'name': 'roles', 'type': 'json', 'options': {'maxSize': 1000000}}, {'name': 'revision', 'type': 'number'}],
            [{'full_name': 'Original', 'roles': [{'role_title': 'Director'}], 'revision': 0}])
        self.before = people[0]
        self.org = orgs[0]
        self.writer = Writer(self.pb.url, self.pb.email, self.pb.password, self.pb.root/'ledger.jsonl')

    def payload(self, name='First'):
        return {'collection': 'people', 'id': self.before['id'], 'action': 'update',
                'expected_revision': 0, 'expected_updated': self.before['updated'],
                'before': {'full_name': 'Original'}, 'fields': {'full_name': name}}

    def send(self, payload, auth=True):
        return requests.post(self.pb.url+ROUTE, json=payload,
            headers=self.writer.headers if auth else {}, timeout=10)

    def organisation(self, with_revision=True):
        collection = self.pb.client.collection('organisations')
        fields = [{'name': 'full_name', 'type': 'text'}, {'name': 'is_manually_edited', 'type': 'bool'}]
        if with_revision:
            fields.append({'name': 'revision', 'type': 'number'})
        self.pb.client.request('PATCH', '/api/collections/organisations',
                               {'schema': collection['schema'] + fields})
        values = {
            'name': 'Old Group', 'full_name': 'Old Group Berhad', 'website': 'https://company.example',
            'leadership_url': 'https://company.example/leadership'}
        if with_revision:
            values['revision'] = 0
        return self.pb.client.request('PATCH', '/api/collections/organisations/records/'+self.org['id'], values)

    def organisation_payload(self, before, fields=None):
        fields = fields if fields is not None else {'name': 'New Group', 'full_name': 'New Group Berhad'}
        return {'collection': 'organisations', 'id': before['id'], 'action': 'update',
                'expected_revision': before.get('revision', 0), 'expected_updated': before['updated'],
                'before': {key: before.get(key) for key in fields}, 'fields': fields}

    def test_organisation_name_update_preserves_unrelated_data(self):
        before = self.organisation()
        response = self.send(self.organisation_payload(before))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'applied')
        row = self.writer.get('organisations', before['id'])
        self.assertEqual((row['name'], row['full_name'], row['revision']),
                         ('New Group', 'New Group Berhad', 1))
        for key in before.keys() - {'name', 'full_name', 'revision', 'updated'}:
            self.assertEqual(row[key], before[key], key)
        self.assertEqual(self.writer.get('people', self.before['id']), self.before)

    def test_organisation_single_name_field_and_exact_retry(self):
        before = self.organisation()
        payload = self.organisation_payload(before, {'full_name': 'New Legal Name Berhad'})
        first = self.send(payload)
        self.assertEqual(first.status_code, 200, first.text)
        written = self.writer.get('organisations', before['id'])
        self.assertEqual(written['name'], before['name'])
        second = self.send(payload)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()['outcome'], 'already_applied')
        self.assertEqual(self.writer.get('organisations', before['id']), written)
        self.assertEqual(written['revision'], 1)

    def test_organisation_cas_rejects_changed_revision_timestamp_or_before(self):
        before = self.organisation()
        payload = self.organisation_payload(before)
        for changed in [{'expected_revision': 1}, {'expected_updated': '2000-01-01 00:00:00.000Z'},
                        {'before': {'name': 'Different', 'full_name': before['full_name']}}]:
            with self.subTest(changed=changed):
                response = self.send({**payload, **changed})
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), before)

    def test_organisation_concurrent_names_have_one_winner(self):
        before = self.organisation()
        payloads = [self.organisation_payload(before, {'name': name}) for name in ('First Group', 'Second Group')]
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(self.send, payloads))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
        row = self.writer.get('organisations', before['id'])
        self.assertEqual(row['revision'], 1)
        self.assertEqual(row['full_name'], before['full_name'])

    def test_organisation_create_other_fields_and_invalid_name_values_are_rejected(self):
        before = self.organisation()
        payload = self.organisation_payload(before)
        attempts = [{**payload, 'action': 'create', 'id': 'newcompany00001'}]
        for fields in [{'website': 'https://other.example'}, {'org_id': 'ORG_OTHER'},
                       {'name': 'New Group', 'leadership_url': 'https://other.example'},
                       {'name': ''}, {'full_name': '   '}, {'name': None}, {'name': 123},
                       {'full_name': {'nested': 'Name'}}]:
            attempts.append(self.organisation_payload(before, fields))
        for attempt in attempts:
            with self.subTest(fields=attempt['fields'], action=attempt['action']):
                response = self.send(attempt)
                self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), before)
        rows = self.pb.client.request('GET', '/api/collections/organisations/records')
        self.assertEqual(rows['totalItems'], 1)

    def test_organisation_manual_record_cannot_be_changed(self):
        before = self.organisation()
        before = self.pb.client.request('PATCH', '/api/collections/organisations/records/'+before['id'],
                                        {'is_manually_edited': True})
        response = self.send(self.organisation_payload(before))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), before)

    def test_organisation_protection_is_checked_before_idempotent_retry(self):
        before = self.organisation()
        payload = self.organisation_payload(before)
        response = self.send(payload)
        self.assertEqual(response.status_code, 200, response.text)
        protected = self.pb.client.request('PATCH', '/api/collections/organisations/records/'+before['id'],
                                           {'is_manually_edited': True})
        response = self.send(payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), protected)

    def test_organisation_update_requires_admin_auth(self):
        before = self.organisation()
        payload = self.organisation_payload(before)
        self.assertEqual(self.send(payload, auth=False).status_code, 401)
        self.pb.client.request('POST', '/api/collections/users/records', {
            'email': 'viewer@example.org', 'password': 'Viewer-Test-123', 'passwordConfirm': 'Viewer-Test-123'})
        auth = requests.post(self.pb.url+'/api/collections/users/auth-with-password',
            json={'identity': 'viewer@example.org', 'password': 'Viewer-Test-123'}, timeout=10)
        response = requests.post(self.pb.url+ROUTE, json=payload,
            headers={'Authorization': auth.json()['token']}, timeout=10)
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), before)

    def test_organisation_update_is_blocked_outside_legacy_mode(self):
        before = self.organisation()
        self.pb.client.request('POST', '/api/collections', {'name': 'entity_write_state', 'type': 'base',
            'schema': [{'name': 'mode', 'type': 'text'}]})
        self.assertEqual(self.send(self.organisation_payload(before)).status_code, 409)
        self.pb.client.request('POST', '/api/collections/entity_write_state/records',
                               {'id': 'v2state00000001', 'mode': 'frozen'})
        for mode in ('frozen', 'v2_rehearsal', 'relational_v2'):
            self.pb.client.request('PATCH', '/api/collections/entity_write_state/records/v2state00000001',
                                   {'mode': mode})
            response = self.send(self.organisation_payload(before))
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('organisations', before['id']), before)

    def test_organisation_missing_revision_or_target_is_rejected(self):
        before = self.organisation(with_revision=False)
        response = self.send({**self.organisation_payload(before), 'id': 'missingorg00001'})
        self.assertEqual(response.status_code, 409, response.text)
        response = self.send(self.organisation_payload(before))
        self.assertEqual(response.status_code, 409, response.text)
        row = self.writer.get('organisations', before['id'])
        self.assertEqual((row['name'], row['full_name']), (before['name'], before['full_name']))

    def test_concurrent_writes_have_one_winner(self):
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(self.send, [self.payload('First'), self.payload('Second')]))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
        self.assertEqual(self.writer.get('people', self.before['id'])['revision'], 1)

    def test_exact_lost_response_retry_is_noop(self):
        first = self.send(self.payload())
        second = self.send(self.payload())
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()['outcome'], 'already_applied')
        self.assertEqual(self.writer.get('people', self.before['id'])['revision'], 1)

    def test_writer_detects_update_between_read_and_write(self):
        self.pb.client.request('PATCH', '/api/collections/people/records/'+self.before['id'], {'full_name': 'Other writer'})
        with self.assertRaisesRegex(RuntimeError, '409'):
            self.writer.update('people', self.before['id'], {'full_name': 'First'}, self.before, 'test')
        self.assertEqual(self.writer.get('people', self.before['id'])['full_name'], 'Other writer')

    def test_update_preserves_unrelated_fields_and_advances_revision(self):
        self.writer.update('people', self.before['id'], {'full_name': 'First'}, self.before, 'test')
        row = self.writer.get('people', self.before['id'])
        self.assertEqual(row['roles'], self.before['roles'])
        self.assertEqual(row['revision'], 1)

    def test_no_anonymous_or_schema_field_writes(self):
        self.assertEqual(self.send(self.payload(), auth=False).status_code, 401)
        response = self.send({**self.payload(), 'fields': {'revision': 99}})
        self.assertEqual(response.status_code, 400, response.text)

    def test_frozen_mode_blocks_legacy_cas(self):
        self.pb.client.request('POST', '/api/collections', {'name': 'entity_write_state', 'type': 'base',
            'schema': [{'name': 'mode', 'type': 'text'}]})
        self.pb.client.request('POST', '/api/collections/entity_write_state/records',
                               {'id': 'v2state00000001', 'mode': 'frozen'})
        response = self.send(self.payload())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('people', self.before['id'])['full_name'], 'Original')

    def test_ordinary_user_cannot_use_admin_route(self):
        self.pb.client.request('POST', '/api/collections/users/records', {
            'email': 'viewer@example.org', 'password': 'Viewer-Test-123', 'passwordConfirm': 'Viewer-Test-123'})
        auth = requests.post(self.pb.url+'/api/collections/users/auth-with-password',
            json={'identity': 'viewer@example.org', 'password': 'Viewer-Test-123'}, timeout=10)
        response = requests.post(self.pb.url+ROUTE, json=self.payload(),
            headers={'Authorization': auth.json()['token']}, timeout=10)
        self.assertEqual(response.status_code, 401, response.text)

    def test_schema_without_revision_is_rejected(self):
        col = self.pb.client.collection('people')
        self.pb.client.request('PATCH', '/api/collections/people',
                               {'schema': [f for f in col['schema'] if f['name'] != 'revision']})
        response = self.send(self.payload())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.writer.get('people', self.before['id'])['full_name'], 'Original')

    def test_create_retry_checks_content_not_just_record_id(self):
        row = {'id': 'monthlyperson01', 'full_name': 'New', 'revision': 0}
        self.assertTrue(self.writer.create_missing('people', row, 'test'))
        self.assertFalse(self.writer.create_missing('people', row, 'test'))
        with self.assertRaisesRegex(RuntimeError, '409'):
            self.writer.create_missing('people', {**row, 'full_name': 'Different'}, 'test')

    def test_nested_json_baseline_and_response_retry(self):
        fields = {'roles': [{'role_title': 'Chairman', 'nested': {'a': True}}]}
        self.writer.update('people', self.before['id'], fields, self.before, 'test')
        self.writer.update('people', self.before['id'], fields, self.before, 'test')
        row = self.writer.get('people', self.before['id'])
        self.assertEqual(row['roles'], fields['roles'])
        self.assertEqual(row['revision'], 1)
