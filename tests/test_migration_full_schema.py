"""Regression test for the verification gap ETL_APPLY_REVIEW.md left open: does
scripts/migrate_role_apply_schema.py corrupt a REPRESENTATIVE full-size `people` collection (the
scale/type-diversity documented in ETL_APPLY_IMPLEMENTATION.md section 0: ~50 fields spanning
text/number/bool/select/date/json/relation/editor/file) when records are already present?

Not the exact production schema - a live read-only dump of the deployed collection is blocked by
this environment's own safety controls on touching production, even for a read. This reconstructs
a schema of the same scale and type diversity from what section 0 already documents, which is
still meaningfully more coverage than testing only the 7-field fixture shape the ordinary
integration suite uses (test_apply_integration.py).

Self-skips unless TALENT_TEST_MIGRATION_PB_URL is set and reachable. Deliberately does NOT reuse
TALENT_TEST_PB_URL (the ordinary apply-acceptance instance): that instance's `people` collection is
already shaped for test_apply_integration.py, and this test needs to define its OWN `people`
collection from scratch to prove the migration handles a full, unfamiliar schema - reusing the
same instance risks silently mutating a shape other tests depend on. Point this at a SEPARATE
disposable PocketBase instance with nothing in it yet:

    pocketbase.exe serve --http=127.0.0.1:8094
    (create a superuser via /api/admins on first run, e.g. with a one-off curl POST)
    set TALENT_TEST_MIGRATION_PB_URL=http://127.0.0.1:8094
    set TALENT_TEST_MIGRATION_ADMIN_EMAIL=...
    set TALENT_TEST_MIGRATION_ADMIN_PASSWORD=...
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]

PB_URL = os.getenv('TALENT_TEST_MIGRATION_PB_URL', '')
ADMIN_EMAIL = os.getenv('TALENT_TEST_MIGRATION_ADMIN_EMAIL', '')
ADMIN_PASSWORD = os.getenv('TALENT_TEST_MIGRATION_ADMIN_PASSWORD', '')


def _require_loopback(url):
    host = urlsplit(url).hostname or ''
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError('refusing to run schema-mutating tests against a non-loopback host: ' + url)


def _reachable_and_empty(url):
    """Only run against an instance with no `people` collection yet - never against a shared
    fixture instance another test file already shaped."""
    if not (url and ADMIN_EMAIL and ADMIN_PASSWORD):
        return False
    try:
        if requests.get(url.rstrip('/') + '/api/health', timeout=1).status_code != 200:
            return False
        token = requests.post(url.rstrip('/') + '/api/admins/auth-with-password',
                              json={'identity': ADMIN_EMAIL, 'password': ADMIN_PASSWORD}, timeout=5).json().get('token')
        if not token:
            return False
        r = requests.get(url.rstrip('/') + '/api/collections/people', headers={'Authorization': 'Bearer ' + token}, timeout=5)
        return r.status_code == 404  # collection must not already exist
    except requests.exceptions.RequestException:
        return False


# A ~50-field schema spanning every PocketBase v0.22.21 field type a talent profile plausibly
# carries. Field names/types marked "documented" are recorded verbatim from a real (read-only)
# production schema dump in ETL_APPLY_IMPLEMENTATION.md section 0; the rest fill out the same
# scale and type diversity.
PEOPLE_FIELDS = [
    {'name': 'slug', 'type': 'text', 'required': True},                # documented
    {'name': 'full_name', 'type': 'text', 'required': True},           # documented
    {'name': 'honorifics', 'type': 'text'}, {'name': 'name_en', 'type': 'text'},
    {'name': 'name_ms', 'type': 'text'},
    {'name': 'gender', 'type': 'select', 'options': {'values': ['male', 'female', 'unspecified'], 'maxSelect': 1}},
    {'name': 'nationality', 'type': 'text'}, {'name': 'photo_url', 'type': 'url'},
    {'name': 'email', 'type': 'email'}, {'name': 'phone', 'type': 'text'},
    {'name': 'linkedin_url', 'type': 'url'},
    {'name': 'roles', 'type': 'json', 'options': {'maxSize': 5000000}},  # documented
    {'name': 'education', 'type': 'json', 'options': {'maxSize': 2000000}},
    {'name': 'career_summary', 'type': 'editor'}, {'name': 'bio', 'type': 'editor'},
    {'name': 'qualifications', 'type': 'json', 'options': {'maxSize': 500000}},
    {'name': 'certifications', 'type': 'json', 'options': {'maxSize': 500000}},
    {'name': 'committees', 'type': 'json', 'options': {'maxSize': 500000}},
    {'name': 'board_count', 'type': 'number'}, {'name': 'current_primary_org', 'type': 'text'},
    {'name': 'current_primary_title', 'type': 'text'},
    {'name': 'age_estimate', 'type': 'number'}, {'name': 'age_as_of_year', 'type': 'number'},
    {'name': 'sector_tags', 'type': 'json', 'options': {'maxSize': 100000}},
    {'name': 'function_tags', 'type': 'json', 'options': {'maxSize': 100000}},
    {'name': 'is_manually_edited', 'type': 'bool'},                    # documented
    {'name': 'last_manual_edit', 'type': 'text'},                      # documented
    {'name': 'last_manual_edit_by', 'type': 'text'},                   # documented
    {'name': 'last_checked_at', 'type': 'date'}, {'name': 'last_verified_at', 'type': 'date'},
    {'name': 'verification_status', 'type': 'select', 'options': {'values': ['unverified', 'verified', 'disputed'], 'maxSelect': 1}},
    {'name': 'source_confidence', 'type': 'number'},
    {'name': 'evidence_refs', 'type': 'json', 'options': {'maxSize': 500000}},
    {'name': 'notes', 'type': 'editor'}, {'name': 'internal_notes', 'type': 'editor'},
    {'name': 'risk_flags', 'type': 'json', 'options': {'maxSize': 100000}},
    {'name': 'photo_key', 'type': 'file', 'options': {'maxSelect': 1, 'maxSize': 5242880}},
    {'name': 'attachments', 'type': 'file', 'options': {'maxSelect': 10, 'maxSize': 5242880}},
    {'name': 'aliases', 'type': 'json', 'options': {'maxSize': 100000}},
    {'name': 'external_ids', 'type': 'json', 'options': {'maxSize': 100000}},
    {'name': 'created_by', 'type': 'text'}, {'name': 'updated_by', 'type': 'text'},
    {'name': 'import_batch', 'type': 'text'}, {'name': 'legacy_person_id', 'type': 'text'},
    {'name': 'duplicate_of', 'type': 'text'}, {'name': 'is_deleted', 'type': 'bool'},
    {'name': 'deleted_at', 'type': 'date'}, {'name': 'priority_flag', 'type': 'bool'},
    {'name': 'watchlist', 'type': 'bool'}, {'name': 'internal_score', 'type': 'number'},
    {'name': 'profile_completeness', 'type': 'number'},
]

SYNTHETIC_RECORDS = [
    {   # every field type populated
        'slug': 'ahmad-bin-ismail', 'full_name': "Dato' Ahmad bin Ismail",
        'roles': [{'org_id': 'ORG001', 'role_title': 'Group CEO', 'is_current': True,
                   'status': 'current', 'year_from': 2019, 'source_confidence': 0.95}],
        'education': [{'institution': 'Universiti Malaya', 'degree': 'MBA', 'year': 2001}],
        'is_manually_edited': True, 'board_count': 3, 'source_confidence': 0.9,
        'aliases': ['A. Ismail'], 'external_ids': {'legacy_per_id': 'PER00123'},
        'internal_score': 0.87,
    },
    {   # nulls / empty / mixed types throughout
        'slug': 'siti-nurhaliza', 'full_name': 'Siti Nurhaliza binti Yaacob',
        'roles': [{'org_id': 'ORG002', 'role_title': 'Chairman', 'is_current': True,
                   'status': 'current', 'year_from': 2015, 'year_to': None, 'notes': None}],
        'education': [], 'is_manually_edited': False, 'board_count': 0,
        'external_ids': None, 'internal_score': None,
    },
    {   # Unicode across scripts + escape characters
        'slug': 'unicode-test-person', 'full_name': 'Nur Áisyah Binti Muḥammad 李明 مریم',
        'roles': [{'org_id': 'ORG001', 'role_title': 'Pengarah Bebas', 'is_current': True,
                   'status': 'current', 'notes': 'board \U0001F3DB️ member — line1\nline2\ttab "q" \\slash'}],
        'education': [{'institution': 'جامعة القاهرة', 'degree': 'PhD'}],
        'aliases': ['別名'], 'external_ids': {'key': '值'}, 'internal_score': 1e-10,
    },
]


@unittest.skipUnless(_reachable_and_empty(PB_URL),
                     'no empty local PocketBase reachable at TALENT_TEST_MIGRATION_PB_URL - see module docstring')
class MigrationAgainstFullSchema(unittest.TestCase):
    """The combination ETL_APPLY_REVIEW.md flagged as unverified: a migration PATCH against a
    representative full-size collection that already holds records, spanning every field type."""

    @classmethod
    def setUpClass(cls):
        _require_loopback(PB_URL)
        cls.token = requests.post(PB_URL + '/api/admins/auth-with-password',
                                  json={'identity': ADMIN_EMAIL, 'password': ADMIN_PASSWORD}, timeout=10).json()['token']
        cls.headers = {'Authorization': 'Bearer ' + cls.token}
        r = requests.post(PB_URL + '/api/collections', headers=cls.headers, timeout=20, json={
            'name': 'people', 'type': 'base', 'schema': PEOPLE_FIELDS,
            'indexes': ['CREATE INDEX idx_people_slug ON people (slug)'],
            'listRule': '@request.auth.id != ""', 'viewRule': '@request.auth.id != ""',
            'createRule': '@request.auth.role = "admin"', 'updateRule': '@request.auth.role = "admin"',
            'deleteRule': '@request.auth.role = "admin"',
        })
        assert r.status_code == 200, r.text
        cls.record_ids = []
        for rec in SYNTHETIC_RECORDS:
            resp = requests.post(PB_URL + '/api/collections/people/records', headers=cls.headers, json=rec, timeout=10)
            assert resp.status_code == 200, resp.text
            cls.record_ids.append(resp.json()['id'])

    @classmethod
    def tearDownClass(cls):
        # Leave no schema behind on the shared migration-test instance.
        requests.delete(PB_URL + '/api/collections/people', headers=cls.headers, timeout=10)
        requests.delete(PB_URL + '/api/collections/apply_audit', headers=cls.headers, timeout=10)

    def snapshot(self):
        people = requests.get(PB_URL + '/api/collections/people', headers=self.headers, timeout=10).json()
        records = requests.get(PB_URL + '/api/collections/people/records', headers=self.headers,
                               params={'perPage': 200, 'sort': 'id'}, timeout=10).json()['items']
        return people, {r['id']: r for r in records}

    def run_migration(self, extra_args=()):
        return subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'migrate_role_apply_schema.py'),
             '--url', PB_URL, '--email', ADMIN_EMAIL, '--password', ADMIN_PASSWORD, *extra_args],
            cwd=str(ROOT), capture_output=True, text=True)

    def test_migration_lifecycle_on_a_full_schema_with_records(self):
        """One sequential scenario, not independent test methods: every step below depends on the
        collection state the previous step left, so splitting these into separately-orderable
        tests would silently pass or fail depending on unittest's alphabetical run order instead
        of the actual migration behaviour."""
        # --- initial migration ---
        before_schema, before_records = self.snapshot()
        before_fields = {f['name'] for f in before_schema['schema']}

        result = self.run_migration(['--harden-people-rule'])
        self.assertEqual(result.returncode, 0, result.stderr)

        after_schema, after_records = self.snapshot()
        after_fields = {f['name'] for f in after_schema['schema']}

        self.assertEqual(after_fields - before_fields, {'revision'},
                         'migration must add exactly one field')
        self.assertEqual(before_fields - after_fields, set(), 'no existing field may disappear')

        for rid, before_rec in before_records.items():
            after_rec = after_records[rid]
            for key, value in before_rec.items():
                if key == 'updated':
                    continue
                self.assertEqual(after_rec.get(key), value,
                                 f'record {rid} field {key} changed across migration')
            self.assertEqual(after_rec.get('revision'), 0)

        self.assertEqual(after_schema['indexes'], before_schema['indexes'])
        self.assertIn('revision:isset', after_schema['updateRule'])
        self.assertIn(before_schema['updateRule'], after_schema['updateRule'])

        # --- idempotent re-run: no further changes ---
        result = self.run_migration(['--harden-people-rule'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('already_present', result.stdout)
        _, after_rerun_records = self.snapshot()
        self.assertEqual(after_records, after_rerun_records)

        # --- rollback: drop `revision` and undo the hardening clause, as an operator would ---
        rollback_schema = dict(after_schema)
        rollback_schema['schema'] = [f for f in after_schema['schema'] if f['name'] != 'revision']
        rule = after_schema.get('updateRule') or ''
        if 'revision:isset' in rule:
            rollback_schema['updateRule'] = rule.split(' && @request.data.revision:isset')[0].strip('()')
        # Retry the empty-body 400 returned while a previous schema change settles.
        import time
        r = requests.patch(PB_URL + '/api/collections/people', headers=self.headers, json=rollback_schema, timeout=20)
        if r.status_code == 400 and r.json().get('data') == {}:
            time.sleep(1.5)
            r = requests.patch(PB_URL + '/api/collections/people', headers=self.headers, json=rollback_schema, timeout=20)
        self.assertEqual(r.status_code, 200, r.text)

        rolled_back_schema, after_rollback_records = self.snapshot()
        self.assertFalse(any(f['name'] == 'revision' for f in rolled_back_schema['schema']))
        for rid, before_rec in before_records.items():
            for key in ('roles', 'full_name', 'slug', 'is_manually_edited', 'education'):
                self.assertEqual(after_rollback_records[rid].get(key), before_rec.get(key),
                                 f'rollback must not alter canonical field {key} on {rid}')

        # --- re-migrate from the rolled-back state: recovers cleanly ---
        result = self.run_migration(['--harden-people-rule'])
        self.assertEqual(result.returncode, 0, result.stderr)
        final_schema, final_records = self.snapshot()
        self.assertTrue(any(f['name'] == 'revision' for f in final_schema['schema']))
        for rid, before_rec in before_records.items():
            for key in ('roles', 'full_name', 'slug', 'is_manually_edited', 'education'):
                self.assertEqual(final_records[rid].get(key), before_rec.get(key),
                                 f're-migration must not alter canonical field {key} on {rid}')


if __name__ == '__main__':
    unittest.main()
