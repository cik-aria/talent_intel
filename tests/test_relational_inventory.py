import copy
import importlib.util
import unittest
from pathlib import Path
from talent_ingest.pocketbase import checksum

ROOT = Path(__file__).resolve().parents[1]


def fixture():
    role = {'org_id': 'ORG1', 'organization': 'Example', 'role_title': 'Director',
            'status': 'active', 'is_current': True, 'year_from': 2020,
            'source': 'https://example.org/board', 'extra': {'keep': [1, None, '李']}}
    value = {'schema_version': 1, 'kind': 'pb_snapshot', 'authority': 'pocketbase',
             'source_url': 'https://pb.example', 'fetched_at': '2026-01-01T00:00:00Z',
             'collections': {'organisations': [{'id': 'org000000000001', 'org_id': 'ORG1'}],
                             'people': [{'id': 'person000000001', 'roles': [role, copy.deepcopy(role)],
                                         'risk_notes': 'Unverified legacy text', 'photo_url': 'legacy'}],
                             'deletions': []}}
    value['sha256'] = checksum(value)
    return value


class RelationalInventoryTests(unittest.TestCase):
    def api(self):
        path = ROOT / 'talent_ingest' / 'migration.py'
        self.assertTrue(path.exists(), 'Migration inventory has not been implemented')
        spec = importlib.util.spec_from_file_location('migration_inventory', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def resign(self, data):
        data['sha256'] = checksum({k: v for k, v in data.items() if k != 'sha256'})
        return data

    def test_duplicate_occurrences_get_distinct_stable_ids_and_preserve_payload(self):
        api = self.api(); data = fixture()
        result = api.build_manifest(data)
        histories = result['histories']
        self.assertEqual(len(histories), 2)
        self.assertNotEqual(histories[0]['id'], histories[1]['id'])
        self.assertEqual(histories[0]['legacy_payload'], data['collections']['people'][0]['roles'][0])
        self.assertEqual(histories[0]['company'], 'org000000000001')
        self.assertEqual(result, api.build_manifest(data))

    def test_missing_dangling_and_ambiguous_companies_are_not_guessed(self):
        api = self.api(); data = fixture()
        data['collections']['people'][0]['roles'] = [{'organization': 'Example'}, {'org_id': 'BAD'}, {'org_id': 'ORG1'}]
        data['collections']['organisations'].append({'id': 'org000000000002', 'org_id': 'ORG1'})
        result = api.build_manifest(self.resign(data))
        self.assertTrue(all(h['company'] == '' for h in result['histories']))
        self.assertEqual([h['company_resolution'] for h in result['histories']], ['unresolved', 'unresolved', 'ambiguous'])

    def test_malformed_items_and_containers_are_accounted_for(self):
        api = self.api(); data = fixture()
        data['collections']['people'][0]['roles'] = [None, 'bad', {'role_title': 'Valid'}]
        data['collections']['people'].append({'id': 'person000000002', 'roles': {'not': 'array'}})
        result = api.build_manifest(self.resign(data))
        self.assertEqual(len(result['histories']), 1)
        self.assertEqual(len(result['exceptions']), 3)
        self.assertEqual(result['summary']['role_items'], 3)
        self.assertEqual(result['exceptions'][0]['raw_value'], None)

    def test_conflicting_currency_and_invalid_dates_stay_uncertain(self):
        api = self.api(); data = fixture()
        data['collections']['people'][0]['roles'] = [
            {'status': 'ended', 'is_current': True, 'year_from': 2020, 'year_to': 2010},
            {'status': 'active', 'is_current': True, 'year_from': 'unknown', 'month_from': 13}]
        result = api.build_manifest(self.resign(data))
        self.assertEqual([h['appointment_status'] for h in result['histories']], ['uncertain', 'uncertain'])
        self.assertEqual(result['histories'][1]['start_precision'], 'unknown')
        self.assertEqual(result['histories'][1]['primary_role'], 'unknown')

    def test_tampered_snapshot_rejected(self):
        api = self.api(); data = fixture(); data['collections']['people'][0]['roles'] = []
        with self.assertRaisesRegex(ValueError, 'checksum'):
            api.build_manifest(data)

    def test_duplicate_native_id_rejected(self):
        api = self.api(); data = fixture()
        data['collections']['people'].append(copy.deepcopy(data['collections']['people'][0]))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            api.build_manifest(self.resign(data))

    def test_legacy_risk_and_photos_preserved_without_verified_events(self):
        api = self.api(); result = api.build_manifest(fixture())
        self.assertEqual(result['legacy_people'][0]['risk_notes'], 'Unverified legacy text')
        self.assertEqual(result['legacy_people'][0]['photo_url'], 'legacy')
        self.assertNotIn('risk_records', result)
        self.assertTrue(all(h['verification_status'] == 'legacy_unverified' and not h['last_verified_at'] for h in result['histories']))


if __name__ == '__main__':
    unittest.main()
