import copy
import unittest
from pathlib import Path
from relational_fixture import Fixture, historical_snapshot
from test_migration_full_schema import PEOPLE_FIELDS, SYNTHETIC_RECORDS
from talent_ingest.relational_schema import migrate
from talent_ingest.migration import build_manifest, backfill, verify_backfill, person_payload

ROOT = Path(__file__).resolve().parents[1]


class RelationalBackfillIntegration(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(ROOT / 'scripts/pb_rehearsal_hooks/relational_shadow.pb.js')
        self.addCleanup(self.pb.close)
        people = copy.deepcopy(SYNTHETIC_RECORDS)
        people[0]['roles'].append(copy.deepcopy(people[0]['roles'][0]))
        people[0]['roles'][0]['large_legacy_integer'] = 9007199254740993
        people[1]['roles'].append(None)
        people[2]['roles'] = {'malformed': 'preserve this container'}
        self.people, self.orgs = self.pb.seed(PEOPLE_FIELDS, people)
        self.snapshot = historical_snapshot(self.people, self.orgs)
        self.manifest = build_manifest(self.snapshot)
        migrate(self.pb.client, dry_run=False)

    def test_crash_resume_and_exact_raw_archive(self):
        def crash(*_): raise RuntimeError('simulated client crash after committed person')
        with self.assertRaisesRegex(RuntimeError, 'simulated'):
            backfill(self.pb.client, self.manifest, self.snapshot, after_person=crash)
        self.assertEqual(len(self.pb.client.records('migration_checkpoints')), 1)
        result = backfill(self.pb.client, self.manifest, self.snapshot)
        self.assertEqual(result['already_applied'], 1)
        self.assertEqual(result['applied'], 2)
        verified = verify_backfill(self.pb.client, self.manifest, self.snapshot)
        self.assertTrue(verified['raw_payloads_recoverable'])
        self.assertEqual(len(self.pb.client.records('person_history')), len(self.manifest['histories']))
        result = backfill(self.pb.client, self.manifest, self.snapshot)
        self.assertEqual(result, {'applied': 0, 'already_applied': 3, 'authority_mode': 'legacy'})
        current = {p['id']: p for p in self.pb.client.records('people')}
        for p in self.people:
            self.assertEqual(current[p['id']]['roles'], p['roles'])

    def test_bad_history_rolls_back_entire_person_and_checkpoint(self):
        backfill(self.pb.client, self.manifest, self.snapshot)
        # A separate synthetic person lets us exercise the server transaction rollback directly.
        person = self.pb.client.request('POST', '/api/collections/people/records', {
            'slug': 'rollback-person', 'full_name': 'Rollback Person', 'roles': []})
        rows = copy.deepcopy(self.manifest['histories'][:2])
        for i, row in enumerate(rows):
            row['id'] = 'rollback000000' + str(i)
            row['migration_key'] = 'rollback-key-' + str(i)
            row['person'] = person['id']
        rows[1]['company'] = 'absent000000001'
        payload = person_payload(self.manifest, person, rows, [], person)
        with self.assertRaises(RuntimeError):
            self.pb.client.request('POST', '/api/talent/migration/shadow-person', payload)
        ids = {r['id'] for r in self.pb.client.records('person_history')}
        self.assertNotIn(rows[0]['id'], ids)
        self.assertNotIn(payload['checkpoint_id'], {c['id'] for c in self.pb.client.records('migration_checkpoints')})

    def test_missing_committed_history_is_reported_as_corruption(self):
        backfill(self.pb.client, self.manifest, self.snapshot)
        row = self.manifest['histories'][0]
        # Admin deletion is outside ordinary app permissions; verification must detect it.
        response = self.pb.client.session.delete(self.pb.url + '/api/collections/person_history/records/' + row['id'], timeout=5)
        self.assertEqual(response.status_code, 204)
        with self.assertRaisesRegex(ValueError, 'missing or changed'):
            verify_backfill(self.pb.client, self.manifest, self.snapshot)

    def test_verification_rejects_corrupted_provenance(self):
        backfill(self.pb.client, self.manifest, self.snapshot)
        changes = [('record_evidence', 'field_path', 'wrong'),
                   ('record_evidence', 'raw_value', {'wrong': True}),
                   ('migration_checkpoints', 'history_count', 99),
                   ('migration_checkpoints', 'payload_sha256', 'wrong'),
                   ('migration_checkpoints', 'exceptions', [{'wrong': True}]),
                   ('sources', 'content_sha256', 'wrong'),
                   ('sources', 'source_kind', 'web_capture'),
                   ('migration_batches', 'manifest_sha256', 'wrong')]
        for collection, field, bad in changes:
            with self.subTest(collection=collection, field=field):
                record = self.pb.client.records(collection)[0]
                path = '/api/collections/' + collection + '/records/' + record['id']
                self.pb.client.request('PATCH', path, {field: bad})
                try:
                    with self.assertRaises(ValueError):
                        verify_backfill(self.pb.client, self.manifest, self.snapshot)
                finally:
                    self.pb.client.request('PATCH', path, {field: record[field]})

    def test_person_changed_after_planning_is_rejected(self):
        p = self.people[0]
        self.pb.client.request('PATCH', '/api/collections/people/records/' + p['id'], {'roles': []})
        with self.assertRaisesRegex(ValueError, 'baseline changed'):
            backfill(self.pb.client, self.manifest, self.snapshot)
        self.assertEqual(self.pb.client.records('person_history'), [])


if __name__ == '__main__': unittest.main()
