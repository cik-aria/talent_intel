from copy import deepcopy
import unittest
import requests
from relational_fixture import Fixture
from test_migration_full_schema import PEOPLE_FIELDS, SYNTHETIC_RECORDS
from talent_ingest.relational_schema import migrate, load_contract


class RelationalSchemaIntegration(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(); self.addCleanup(self.pb.close)
        self.people, self.orgs = self.pb.seed(PEOPLE_FIELDS, SYNTHETIC_RECORDS)

    def test_repeat_migration_preserves_50_field_records_and_restores(self):
        client = self.pb.client
        original = client.collection('people')
        before = client.records('people')
        self.assertTrue(migrate(client, dry_run=True)['actions'])
        self.assertIsNone(client.collection('person_history'))
        self.assertTrue(migrate(client, dry_run=False)['actions'])
        self.assertEqual(migrate(client, dry_run=False)['actions'], [])
        after_schema = client.collection('people')
        self.assertEqual(after_schema['schema'][:len(original['schema'])], original['schema'])
        for field in ('listRule', 'viewRule', 'createRule', 'updateRule', 'deleteRule', 'indexes'):
            self.assertEqual(after_schema[field], original[field])
        after = client.records('people')
        for old, new in zip(before, after):
            for key, value in old.items(): self.assertEqual(new[key], value, key)
        blob = self.pb.data / 'storage' / 'migration-proof.txt'
        blob.parent.mkdir(exist_ok=True)
        blob.write_bytes(b'isolated-source-artifact')
        all_schemas = {name: client.collection(name)['schema'] for name in load_contract()['collections']}
        self.pb.restore_copy()
        self.assertEqual((self.pb.data / 'storage/migration-proof.txt').read_bytes(), b'isolated-source-artifact')
        self.assertEqual(self.pb.client.records('people'), after)
        self.assertEqual({n: self.pb.client.collection(n)['schema'] for n in all_schemas}, all_schemas)
        self.assertEqual(migrate(self.pb.client, dry_run=False)['actions'], [])

    def test_partial_resume_relations_and_private_api(self):
        client = self.pb.client
        spec = load_contract()['collections']['person_history']
        client.request('POST', '/api/collections', {'name': 'person_history', 'type': 'base',
             'schema': [f for f in spec['fields'] if f['type'] != 'relation'], 'indexes': spec['indexes']})
        migrate(client, dry_run=False)
        fields = {f['name']: f for f in client.collection('person_history')['schema']}
        self.assertEqual(fields['person']['options']['collectionId'], client.collection('people')['id'])
        self.assertFalse(fields['company']['options']['cascadeDelete'])
        row = client.request('POST', '/api/collections/person_history/records', {
            'person': self.people[0]['id'], 'company_resolution': 'unresolved',
            'start_precision': 'unknown', 'primary_role': 'unknown', 'concurrent': 'unknown'})
        self.assertEqual(row['start_year'], 0)
        self.assertEqual(row['start_precision'], 'unknown')
        self.assertEqual(row['primary_role'], 'unknown')
        self.assertEqual(row['company'], '')
        for method in ('get', 'post'):
            response = getattr(requests, method)(self.pb.url + '/api/collections/person_history/records', timeout=5)
            self.assertIn(response.status_code, (401, 403))

    def test_mismatch_fails_before_creating_shadow_collections(self):
        client = self.pb.client
        people = client.collection('people')
        people['schema'].append({'name': 'revision', 'type': 'text'})
        client.request('PATCH', '/api/collections/' + people['id'], people)
        with self.assertRaisesRegex(ValueError, 'incompatible'): migrate(client, dry_run=False)
        self.assertIsNone(client.collection('person_history'))


if __name__ == '__main__': unittest.main()
