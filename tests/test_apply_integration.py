"""Test role-apply transactions against an isolated local PocketBase instance.

Configure TALENT_TEST_PB_URL and the test account variables. The suite skips
when the instance is unavailable and rejects non-loopback targets before
writes. It requires the role-apply hook and its schema. Never use a production
database, including a production copy served through a local tunnel."""
import os
import threading
from unittest.mock import patch
from urllib.parse import urlsplit
import unittest
import uuid

import requests

from talent_ingest import apply as apply_module
from talent_ingest.apply import ReviewerClient, apply_row, idempotency_key

PB_URL = os.getenv('TALENT_TEST_PB_URL', 'http://127.0.0.1:8091')
ADMIN_EMAIL = os.getenv('TALENT_TEST_PB_ADMIN_EMAIL', 'test@example.com')
ADMIN_PASSWORD = os.getenv('TALENT_TEST_PB_ADMIN_PASSWORD', 'testpassword123')
REVIEWER_EMAIL = os.getenv('TALENT_TEST_PB_REVIEWER_EMAIL', 'reviewer@example.com')
REVIEWER_PASSWORD = os.getenv('TALENT_TEST_PB_REVIEWER_PASSWORD', 'reviewerpass123')


def _require_loopback(url):
    host = urlsplit(url).hostname or ''
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError('refusing to run write-path integration tests against a non-loopback host: ' + url)


def _reachable(url):
    try:
        return requests.get(url.rstrip('/') + '/api/health', timeout=1).status_code == 200
    except requests.exceptions.RequestException:
        return False


@unittest.skipUnless(_reachable(PB_URL), 'no local PocketBase reachable at ' + PB_URL)
class ApplyAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _require_loopback(PB_URL)
        cls.admin_token = requests.post(
            PB_URL + '/api/admins/auth-with-password',
            json={'identity': ADMIN_EMAIL, 'password': ADMIN_PASSWORD}, timeout=10).json()['token']

    def admin_headers(self):
        return {'Authorization': 'Bearer ' + self.admin_token}

    def make_person(self, roles):
        response = requests.post(PB_URL + '/api/collections/people/records', headers=self.admin_headers(),
                                  json={'slug': 'itest-' + uuid.uuid4().hex[:8], 'full_name': 'Integration Test Person',
                                        'roles': roles, 'revision': 0}, timeout=10)
        response.raise_for_status()
        return response.json()['id']

    def get_person(self, person_id):
        return requests.get(PB_URL + f'/api/collections/people/records/{person_id}',
                             headers=self.admin_headers(), timeout=10).json()

    def make_user(self, role):
        email = f'itest-{role}-{uuid.uuid4().hex[:8]}@example.com'
        password = 'testpassword123456'
        response = requests.post(PB_URL + '/api/collections/users/records', headers=self.admin_headers(),
                                  json={'email': email, 'password': password, 'passwordConfirm': password,
                                        'role': role, 'emailVisibility': True}, timeout=10)
        response.raise_for_status()
        token = requests.post(PB_URL + '/api/collections/users/auth-with-password',
                               json={'identity': email, 'password': password}, timeout=10).json()['token']
        return ReviewerClient(PB_URL, token)

    def reviewer_client(self):
        return ReviewerClient.from_env() if os.getenv('PB_REVIEWER_EMAIL') else self._reviewer_client_for_test()

    def _reviewer_client_for_test(self):
        token = requests.post(PB_URL + '/api/collections/users/auth-with-password',
                               json={'identity': REVIEWER_EMAIL, 'password': REVIEWER_PASSWORD}, timeout=10).json()['token']
        return ReviewerClient(PB_URL, token)

    def fake_role_decision_row(self, person_id, org_id, action='add_role', before=None, after=None):
        after = after or {'org_id': org_id, 'role_title': 'Independent Director', 'is_current': True, 'status': 'current'}
        return {
            'proposal_id': 'p-' + uuid.uuid4().hex[:8], 'person_ref': person_id, 'org_id': org_id,
            'action': action, 'before': before, 'after': after, 'evidence_urls': ['https://example.org/roster'],
            'operation_id': uuid.uuid4().hex,
        }

    def raw_apply(self, client, person_id, expected_revision, expected_roles, op_id,
                   operation='add_role', after=None, before=None, key=None, **overrides):
        # Salt with person_id: idempotency_key is otherwise a pure function of (seed, op_id), and
        # this test suite runs repeatedly against the same persistent local database, so a fixed
        # seed would collide with a prior run's audit row for a completely different person.
        payload = {
            'person_id': person_id, 'org_id': 'ORG_TEST', 'expected_revision': expected_revision,
            'expected_roles': expected_roles,
            'idempotency_key': key or idempotency_key('test-role-decision:' + person_id, op_id),
            'operation': operation, 'before': before,
            'after': after if after is not None else {'org_id': 'ORG_TEST', 'role_title': 'Added Role',
                                                       'is_current': True, 'status': 'current'},
            'evidence_urls': ['https://example.org/roster'], 'role_decision_ref': 'test#row',
        }
        payload.update(overrides)
        return client.apply_role_decision(payload)

    def test_stale_baseline_rejected(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        status, body = self.raw_apply(client, person_id, expected_revision=99, expected_roles=[], op_id='stale-1')
        self.assertEqual(status, 409)
        self.assertEqual(body['outcome'], 'conflict')
        self.assertEqual(body['reason'], 'revision_changed')

    def test_concurrent_writers_one_wins(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        results = []

        def attempt(tag):
            status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[],
                                           op_id='race-' + str(tag),
                                           after={'org_id': 'ORG_TEST', 'role_title': 'Writer-' + str(tag)})
            results.append((tag, status, body))

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        applied = [r for r in results if r[1] == 200]
        conflicts = [r for r in results if r[1] == 409]
        self.assertEqual(len(applied), 1, results)
        self.assertEqual(len(conflicts), 9, results)
        final = self.get_person(person_id)
        self.assertEqual(final['revision'], 1)

    def test_retry_same_idempotency_key_is_noop(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        first_role = {'org_id': 'ORG_TEST', 'role_title': 'First'}
        first = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[],
                                op_id='retry-1', after=first_role)
        second = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[],
                                 op_id='retry-1', after=first_role)
        self.assertEqual(first[1]['outcome'], 'applied')
        self.assertEqual(second[1]['outcome'], 'applied')
        self.assertTrue(second[1]['reused'])
        final = self.get_person(person_id)
        self.assertEqual(final['revision'], 1)
        self.assertEqual(final['roles'], [first_role])

    def test_manual_edits_and_unrelated_roles_survive(self):
        client = self._reviewer_client_for_test()
        unrelated = {'org_id': 'ORG_OTHER', 'role_title': 'Chair', 'is_current': True, 'note': 'manually edited by a human'}
        person_id = self.make_person([unrelated])
        row = self.fake_role_decision_row(person_id, 'ORG_TEST')
        status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[unrelated],
                                       op_id=row['operation_id'], after=row['after'])
        self.assertEqual(status, 200, body)
        final = self.get_person(person_id)
        self.assertIn(unrelated, final['roles'])
        self.assertEqual(len(final['roles']), 2)

    def test_unauthenticated_and_superuser_and_wrong_role_rejected(self):
        person_id = self.make_person([])
        payload = {'person_id': person_id, 'org_id': 'ORG_TEST', 'expected_revision': 0,
                   'expected_roles': [], 'idempotency_key': 'anon-1', 'operation': 'add_role',
                   'after': {'org_id': 'ORG_TEST'}, 'evidence_urls': [], 'role_decision_ref': 'x'}
        anon = requests.post(PB_URL + '/api/talent/apply-role-decision', json=payload, timeout=10)
        self.assertEqual(anon.status_code, 401)

        superuser = requests.post(PB_URL + '/api/talent/apply-role-decision', headers=self.admin_headers(),
                                   json={**payload, 'idempotency_key': 'admin-1'}, timeout=10)
        self.assertEqual(superuser.status_code, 401)

    def test_applied_change_recorded_in_apply_audit(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        row = self.fake_role_decision_row(person_id, 'ORG_TEST')
        status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[],
                                       op_id=row['operation_id'], after=row['after'])
        self.assertEqual(status, 200)
        audit = requests.get(PB_URL + '/api/collections/apply_audit/records', headers=self.admin_headers(),
                              params={'filter': f'person_id="{person_id}"'}, timeout=10).json()
        self.assertEqual(audit['totalItems'], 1)
        record = audit['items'][0]
        self.assertEqual(record['outcome'], 'applied')
        self.assertTrue(record['reviewer_id'])
        self.assertNotEqual(record['reviewer_id'], 'human')  # never a caller-supplied string

    def test_apply_row_rejects_when_baseline_moved_since_live_check(self):
        """Drives the real apply_row() (not raw_apply's hand-written expected_revision) against
        the real server, proving the baseline it sends is the one observed at live-check time -
        not a fresh read that would silently accept a decision recorded against stale state."""
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        row = self.fake_role_decision_row(person_id, 'ORG_TEST')
        role_decision = {'observed_revisions': {person_id: 0}, 'observed_roles': {person_id: []},
                         'review_path': 'unused', 'review_sha256': 'unused'}
        # Someone else applies a change out-of-band between live-check and this apply attempt.
        requests.patch(PB_URL + f'/api/collections/people/records/{person_id}', headers=self.admin_headers(),
                        json={'revision': 5, 'roles': [{'title': 'Someone Else Applied This'}]}, timeout=10)
        with patch.object(apply_module, 'verify_row_against_review', return_value=None):
            outcome = apply_row(row, role_decision, 'sha', client=client)
        self.assertEqual(outcome['outcome'], 'conflict')
        final = self.get_person(person_id)
        self.assertEqual(final['roles'], [{'title': 'Someone Else Applied This'}])  # untouched by the rejected apply

    def test_non_admin_role_user_rejected(self):
        person_id = self.make_person([])
        ordinary_user = self.make_user('user')
        status, body = ordinary_user.apply_role_decision({
            'person_id': person_id, 'org_id': 'ORG_TEST', 'expected_revision': 0, 'expected_roles': [],
            'idempotency_key': 'non-admin-' + uuid.uuid4().hex, 'operation': 'add_role',
            'after': {'org_id': 'ORG_TEST'}, 'evidence_urls': [], 'role_decision_ref': 'x',
        })
        self.assertEqual(status, 403)

    # Transaction and retry regressions

    def test_server_refuses_a_client_supplied_roles_array(self):
        """A caller must not be able to write arbitrary JSON into the canonical roles field while
        the audit row describes a different, benign operation. The server computes the array."""
        client = self._reviewer_client_for_test()
        keep = {'org_id': 'ORG_OTHER', 'role_title': 'Chair', 'is_current': True}
        person_id = self.make_person([keep])
        added = {'org_id': 'ORG_TEST', 'role_title': 'Added Role', 'is_current': True}
        status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[keep],
                                       op_id='wipe-' + uuid.uuid4().hex, after=added,
                                       roles=[])  # a wipe smuggled alongside a benign add_role
        self.assertEqual(status, 200, body)
        final = self.get_person(person_id)
        self.assertEqual(final['roles'], [keep, added])  # the smuggled wipe had no effect

    def test_out_of_band_edit_invalidates_the_reviewed_baseline(self):
        """The revision counter only moves when the hook writes. An edit through any other path
        (admin UI, existing edit tooling, a direct PATCH) must still invalidate the baseline."""
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])                      # reviewed baseline: roles=[], revision=0
        sneaked = {'org_id': 'ORG_TEST', 'role_title': 'Added Role', 'is_current': True, 'status': 'current'}
        requests.patch(PB_URL + f'/api/collections/people/records/{person_id}',
                        headers=self.admin_headers(), json={'roles': [sneaked]}, timeout=10)
        self.assertEqual(self.get_person(person_id)['revision'], 0)  # counter untouched by that edit
        status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[],
                                       op_id='oob-' + uuid.uuid4().hex, after=sneaked)
        self.assertEqual(status, 409, body)
        self.assertEqual(body['reason'], 'baseline_roles_changed')
        self.assertEqual(self.get_person(person_id)['roles'], [sneaked])  # no duplicate created

    def test_idempotency_key_reused_with_different_content_is_rejected(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        key = 'reuse-' + uuid.uuid4().hex
        first = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[], op_id='x',
                                key=key, after={'org_id': 'ORG_TEST', 'role_title': 'Reviewed Role'})
        self.assertEqual(first[1]['outcome'], 'applied')
        second = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[], op_id='x',
                                 key=key, after={'org_id': 'ORG_TEST', 'role_title': 'Different Role'})
        self.assertEqual(second[0], 409)
        self.assertEqual(second[1]['outcome'], 'idempotency_mismatch')
        self.assertEqual(self.get_person(person_id)['roles'], [{'org_id': 'ORG_TEST', 'role_title': 'Reviewed Role'}])

    def test_malformed_payloads_are_refused_without_any_canonical_change(self):
        client = self._reviewer_client_for_test()
        person_id = self.make_person([])
        cases = [
            ('after not an object', {'after': 'not an object'}),
            ('expected_roles not a list', {'expected_roles': 'nope'}),
            ('expected_roles entries not objects', {'expected_roles': ['junk', 42]}),
            ('evidence_urls not a list', {'evidence_urls': 'not-a-list'}),
            ('evidence_urls not http', {'evidence_urls': ['javascript:alert(1)']}),
            ('expected_revision not an integer', {'expected_revision': 'zero'}),
            ('unknown operation', {'operation': 'delete_everything'}),
            ('add_role carrying a before role', {'before': {'org_id': 'ORG_TEST'}}),
        ]
        for label, override in cases:
            with self.subTest(label):
                payload = {
                    'person_id': person_id, 'org_id': 'ORG_TEST', 'expected_revision': 0,
                    'expected_roles': [], 'idempotency_key': 'malformed-' + uuid.uuid4().hex,
                    'operation': 'add_role', 'before': None,
                    'after': {'org_id': 'ORG_TEST', 'role_title': 'Added Role'},
                    'evidence_urls': ['https://example.org/roster'], 'role_decision_ref': 'test#row',
                }
                payload.update(override)
                status, body = client.apply_role_decision(payload)
                self.assertEqual(status, 400, f'{label}: {body}')
        final = self.get_person(person_id)
        self.assertEqual(final['roles'], [])
        self.assertEqual(final['revision'], 0)

    def test_change_title_requires_the_reviewed_before_role_to_still_be_present(self):
        client = self._reviewer_client_for_test()
        original = {'org_id': 'ORG_TEST', 'role_title': 'Director', 'is_current': True}
        person_id = self.make_person([original])
        renamed = {'org_id': 'ORG_TEST', 'role_title': 'Senior Director', 'is_current': True}
        status, body = self.raw_apply(client, person_id, expected_revision=0, expected_roles=[original],
                                       op_id='ct-' + uuid.uuid4().hex, operation='change_title',
                                       before=original, after=renamed)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.get_person(person_id)['roles'], [renamed])

    def test_end_role_marks_only_the_reviewed_role_and_keeps_concurrent_appointments(self):
        client = self._reviewer_client_for_test()
        ending = {'org_id': 'ORG_TEST', 'role_title': 'Director', 'is_current': True, 'status': 'current'}
        concurrent = {'org_id': 'ORG_OTHER', 'role_title': 'Chair', 'is_current': True, 'status': 'current'}
        person_id = self.make_person([ending, concurrent])
        ended = {**ending, 'is_current': False, 'status': 'ended', 'effective_to': '2026-02-01'}
        status, body = self.raw_apply(client, person_id, expected_revision=0,
                                       expected_roles=[ending, concurrent], op_id='er-' + uuid.uuid4().hex,
                                       operation='end_role', before=ending, after=ended)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.get_person(person_id)['roles'], [ended, concurrent])

    def test_baseline_survives_the_json_shapes_real_role_records_contain(self):
        """Check baseline canonicalisation for numeric, null, string and Unicode values.
        
        The records are synthetic and do not copy production profiles."""
        shapes = {
            'fractional confidence': {'source_confidence': 0.9},
            'integral float': {'source_confidence': 1.0},
            'zero float': {'source_confidence': 0.0},
            'float needing full precision': {'source_confidence': 0.1 + 0.2},
            'int beyond 2**53': {'tenure_years': 2 ** 53 + 1},
            'null valued keys': {'year_to': None, 'seniority': None},
            'empty strings': {'notes': '', 'org_ref': ''},
            'str in a numeric field': {'year_to': '2024', 'month_from': ''},
            'non-ascii name': {'role_title': 'Pengarah Āgung'},
            'astral plane char': {'notes': 'board \U0001F3DB️ member'},
            'rtl script': {'notes': 'مجلس الإدارة'},
            'nested object': {'meta': {'b': 1, 'a': {'deep': [1, 2, {'z': None}]}}},
            'reversed key order': {'zzz': 1, 'mmm': 2, 'aaa': 3},
            'escapes': {'notes': 'a/b "q" \\ back\nnew\ttab'},
        }
        for label, extra in shapes.items():
            with self.subTest(shape=label):
                existing = {'org_id': 'ORG_TEST', 'role_title': 'Director',
                            'is_current': True, 'status': 'current', **extra}
                person_id = self.make_person([existing])
                observed = self.get_person(person_id)
                added = {'org_id': 'ORG_TEST', 'role_title': 'Added Role',
                         'is_current': True, 'status': 'current'}
                status, body = self.raw_apply(
                    self._reviewer_client_for_test(), person_id, expected_revision=0,
                    expected_roles=observed['roles'], op_id='shape-' + uuid.uuid4().hex,
                    operation='add_role', after=added)
                self.assertEqual(status, 200, 'shape %r was refused: %r' % (label, body))
                self.assertEqual(body['outcome'], 'applied', body)
                final = self.get_person(person_id)
                # The untouched role must survive the apply with its content intact.
                self.assertEqual(final['roles'], [observed['roles'][0], added])


if __name__ == '__main__':
    unittest.main()
