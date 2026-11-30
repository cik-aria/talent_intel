import copy
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class RelationalSchemaTests(unittest.TestCase):
    def api(self):
        path = ROOT / 'talent_ingest' / 'relational_schema.py'
        self.assertTrue(path.exists(), 'Additive schema planner has not been implemented')
        spec = importlib.util.spec_from_file_location('relational_schema', path)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module

    def test_preserves_unrelated_fields_rules_and_indexes(self):
        api = self.api()
        existing = {'id': 'peopleid', 'name': 'people', 'type': 'base',
                    'schema': [{'id': 'keep', 'name': 'extra', 'type': 'text', 'required': True}],
                    'indexes': ['CREATE INDEX keep ON people (extra)'], 'updateRule': 'custom'}
        before = copy.deepcopy(existing)
        result = api.merge_collection(existing, {'fields': [{'name': 'revision', 'type': 'number', 'required': False}], 'indexes': []}, {})
        self.assertEqual(existing, before)
        self.assertEqual(result['schema'][0], before['schema'][0])
        self.assertEqual(result['indexes'], before['indexes'])
        self.assertEqual(result['updateRule'], 'custom')

    def test_existing_wrong_field_type_is_not_overwritten(self):
        api = self.api()
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            api.merge_collection({'name': 'people', 'schema': [{'name': 'revision', 'type': 'text'}], 'indexes': []},
                                 {'fields': [{'name': 'revision', 'type': 'number'}]}, {})

    def test_relations_use_actual_collection_id_and_never_cascade(self):
        api = self.api()
        result = api.materialize({'name': 'person', 'type': 'relation', 'target': 'people',
                                  'options': {'cascadeDelete': False, 'maxSelect': 1}}, {'people': 'actualid'})
        self.assertEqual(result['options']['collectionId'], 'actualid')
        self.assertFalse(result['options']['cascadeDelete'])
        self.assertNotIn('target', result)

    def test_pb_normalized_index_is_not_added_twice(self):
        api = self.api()
        existing = {'name': 'person_history', 'schema': [], 'indexes': [
            "CREATE UNIQUE INDEX \"idx_history\" ON \"person_history\" (\"migration_key\") WHERE migration_key != ''"]}
        spec = {'fields': [], 'indexes': ["CREATE UNIQUE INDEX idx_history ON person_history (migration_key) WHERE migration_key != ''"]}
        self.assertEqual(api.merge_collection(existing, spec, {})['indexes'], existing['indexes'])

    def test_multivalue_select_cannot_satisfy_single_value_contract(self):
        api = self.api()
        current = {'name': 'person_history', 'schema': [{'name': 'primary_role', 'type': 'select',
                    'options': {'values': ['true', 'false', 'unknown'], 'maxSelect': 5}}], 'indexes': []}
        expected = {'fields': [{'name': 'primary_role', 'type': 'select',
                    'options': {'values': ['true', 'false', 'unknown'], 'maxSelect': 1}}]}
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            api.merge_collection(current, expected, {})

    def test_remote_or_credentialed_target_rejected(self):
        api = self.api()
        for url in ['https://production.example', 'http://user:pass@127.0.0.1:8090', 'http://127.0.0.1:8090/path']:
            with self.assertRaises(ValueError): api.require_loopback(url)

    def test_contract_has_no_cascades_and_all_targets_exist(self):
        api = self.api(); contract = api.load_contract()
        api.validate_contract(contract)
        bad = copy.deepcopy(contract)
        bad['collections']['person_history']['fields'][0]['target'] = 'missing'
        with self.assertRaises(ValueError): api.validate_contract(bad)


if __name__ == '__main__': unittest.main()
