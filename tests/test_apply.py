import importlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import test_role_decisions as role_fixtures

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class ApplyModule(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1] / 'talent_ingest/apply.py').exists(), 'apply module missing')
        self.module = importlib.import_module('talent_ingest.apply')

    def test_build_patch_add_role_preserves_unrelated_roles(self):
        existing = [{'org_id': 'ORG_OTHER', 'role_title': 'Chair', 'is_current': True}]
        row = {'action': 'add_role', 'after': {'org_id': 'ORG00417', 'role_title': 'Independent Director', 'is_current': True}}
        result = self.module.build_patch(existing, row)
        self.assertEqual(result, existing + [row['after']])
        self.assertIsNot(result, existing)  # never mutate the caller's list

    def test_build_patch_change_title_touches_only_the_matched_role(self):
        role_a = {'org_id': 'ORG_OTHER', 'role_title': 'Chair', 'is_current': True}
        role_b = {'org_id': 'ORG00417', 'role_title': 'Independent Director', 'is_current': True}
        after = {**role_b, 'role_title': 'Senior Independent Director'}
        result = self.module.build_patch([role_a, role_b], {'action': 'change_title', 'before': role_b, 'after': after})
        self.assertEqual(result, [role_a, after])
        self.assertEqual(result[0], role_a)  # unrelated role is byte-for-byte identical

    def test_build_patch_rejects_when_live_role_no_longer_matches_reviewed_before(self):
        role_b = {'org_id': 'ORG00417', 'role_title': 'Independent Director', 'is_current': True}
        drifted = {'org_id': 'ORG00417', 'role_title': 'Something Else Entirely', 'is_current': True}
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            self.module.build_patch([drifted], {'action': 'change_title', 'before': role_b, 'after': dict(role_b)})

    def test_idempotency_key_is_stable_for_same_inputs_and_differs_otherwise(self):
        k1 = self.module.idempotency_key('deadbeef', 'op-1')
        k2 = self.module.idempotency_key('deadbeef', 'op-1')
        k3 = self.module.idempotency_key('deadbeef', 'op-2')
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_reviewer_client_requires_named_reviewer_credentials_not_superuser(self):
        with patch.dict('os.environ', {'POCKETBASE_URL': 'https://pb.example',
                                        'PB_REVIEWER_EMAIL': '', 'PB_REVIEWER_PASSWORD': ''}, clear=False):
            with patch('dotenv.load_dotenv'):
                with self.assertRaisesRegex(ValueError, 'reviewer'):
                    self.module.ReviewerClient.from_env()


class ApplyAgainstRoleDecision(role_fixtures.RoleDecisionFixture):
    """Builds a real, hash-verified role_decision.json (via the fixture chain in
    test_role_decisions.py) and exercises apply.py's request-building/response-parsing against
    a mocked ReviewerClient - the transactional guarantee itself is proven against a real
    PocketBase instance in test_apply_integration.py, not re-asserted here via mocks."""

    def ready_role_decision_path(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                    effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        with patch('talent_ingest.pocketbase.Client.from_env', return_value=Mock(get_json=lambda path, params: {'revision': 0})):
            result = self.module.record_role_decisions(self.save(template), live_check=True)
        self.assertEqual(result['status'], 'ready_for_apply')
        return Path(result['role_decision_path'])

    def setUp(self):
        super().setUp()
        self.apply = importlib.import_module('talent_ingest.apply')

    def test_apply_row_sends_reviewed_baseline_and_never_a_client_built_roles_array(self):
        """The server computes the new roles array from the reviewed before/after pair. Sending a
        client-built array let a caller write arbitrary JSON into a canonical field while the
        audit row described a different, benign-looking operation."""
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        client = Mock()
        client.apply_role_decision.return_value = (200, {'outcome': 'applied', 'reused': False, 'new_revision': 1, 'audit_id': 'a1'})
        outcome = self.apply.apply_row(row, role_decision, self.apply.digest(path.read_bytes()), client=client)
        self.assertEqual(outcome['outcome'], 'applied')
        sent_payload = client.apply_role_decision.call_args[0][0]
        self.assertNotIn('roles', sent_payload)
        self.assertEqual(sent_payload['expected_revision'], 0)
        self.assertEqual(sent_payload['expected_roles'], [])
        self.assertEqual(sent_payload['after'], row['after'])
        self.assertEqual(sent_payload['operation'], 'add_role')

    def test_apply_row_uses_live_checked_baseline_not_a_fresh_read(self):
        """The CAS baseline must be the revision observed at --live-check time, never a fresh
        read at apply time - a fresh read would only guard the gap between that read and the
        transaction, silently accepting a decision recorded against a since-superseded state."""
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        self.assertEqual(role_decision['observed_revisions'][row['person_ref']], 0)
        client = Mock()
        # The record has since moved on to revision 7 by the time apply runs (a fresh GET would
        # wrongly declare expected_revision=7, defeating the whole point of the baseline check).
        client.get_person.return_value = {'id': 'person', 'roles': [], 'revision': 7}
        client.apply_role_decision.return_value = (409, {'outcome': 'conflict'})
        self.apply.apply_row(row, role_decision, self.apply.digest(path.read_bytes()), client=client)
        sent_payload = client.apply_role_decision.call_args[0][0]
        self.assertEqual(sent_payload['expected_revision'], 0)
        # Apply must not consult live state for the baseline at all: the reviewed observation is
        # the only baseline, so there is no read whose result could be substituted for it.
        client.get_person.assert_not_called()

    def test_apply_row_refuses_when_role_decision_was_never_live_checked(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        role_decision['observed_revisions'] = {}
        row = role_decision['rows'][0]
        with self.assertRaisesRegex(ValueError, 'live-checked'):
            self.apply.apply_row(row, role_decision, 'sha', client=Mock())

    def test_apply_row_maps_conflict_and_auth_responses(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        client = Mock()
        client.get_person.return_value = {'id': 'person', 'roles': [], 'revision': 0}
        for status, expected in ((409, 'conflict'), (401, 'not_authorised'), (403, 'forbidden')):
            client.apply_role_decision.return_value = (status, {'error': 'x'})
            outcome = self.apply.apply_row(row, role_decision, 'sha', client=client)
            self.assertEqual(outcome['outcome'], expected)

    def test_apply_ready_skips_cache_refresh_reasoning_lives_in_scripts_wrapper(self):
        path = self.ready_role_decision_path()
        client = Mock()
        client.get_person.return_value = {'id': 'person', 'roles': [], 'revision': 0}
        client.apply_role_decision.return_value = (200, {'outcome': 'applied', 'reused': False, 'new_revision': 1, 'audit_id': 'a1'})
        result = self.apply.apply_ready(path, client=client)
        self.assertTrue(result['any_applied'])
        self.assertFalse(result['any_conflict'])

    def test_apply_ready_dry_run_makes_no_calls(self):
        path = self.ready_role_decision_path()
        client = Mock()
        result = self.apply.apply_ready(path, client=client, dry_run=True)
        self.assertEqual(result['mode'], 'dry_run')
        client.get_person.assert_not_called()
        client.apply_role_decision.assert_not_called()

    # Tampered decision files
    # role_decision.json is an ordinary file on the reviewer's disk. Apply must rebuild every
    # approved fact from the hash-verified review and identity decision instead of trusting it.

    def test_apply_refuses_a_retargeted_person_ref(self):
        """An approved change must not be redirectable at a different (valid) baseline person."""
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        self.assertNotEqual(row['person_ref'], 'bystander')
        row['person_ref'] = 'bystander'
        role_decision['observed_revisions'] = {'bystander': 0}
        role_decision['observed_roles'] = {'bystander': []}
        with self.assertRaisesRegex(ValueError, 'does not match the confirmed identity'):
            self.apply.apply_row(row, role_decision, 'sha', client=Mock())

    def test_apply_refuses_fabricated_role_content(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        row['after'] = {**row['after'], 'role_title': 'Group CEO (fabricated)'}
        with self.assertRaisesRegex(ValueError, 'does not match the reviewed evidence'):
            self.apply.apply_row(row, role_decision, 'sha', client=Mock())

    def test_apply_refuses_fabricated_evidence_urls(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        row['evidence_urls'] = ['https://fabricated.example/not-reviewed']
        with self.assertRaisesRegex(ValueError, 'does not match the reviewed evidence'):
            self.apply.apply_row(row, role_decision, 'sha', client=Mock())

    def test_apply_refuses_a_tampered_identity_decision_file(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        decision_path = Path(role_decision['decision_path'])
        decision = json.loads(decision_path.read_text(encoding='utf-8'))
        decision['decisions'][0]['person_ref'] = 'bystander'
        decision_path.write_text(json.dumps(decision), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'identity decision changed'):
            self.apply.apply_row(role_decision['rows'][0], role_decision, 'sha', client=Mock())

    def test_apply_refuses_an_operation_id_inconsistent_with_its_content(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        row['operation_id'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'operation_id'):
            self.apply.apply_row(row, role_decision, 'sha', client=Mock())

    def test_apply_maps_idempotency_mismatch_distinctly_from_a_stale_baseline(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        client = Mock()
        client.apply_role_decision.return_value = (409, {'outcome': 'idempotency_mismatch', 'reused': True})
        outcome = self.apply.apply_row(role_decision['rows'][0], role_decision, 'sha', client=client)
        self.assertEqual(outcome['outcome'], 'idempotency_mismatch')

    def test_a_server_roles_count_that_contradicts_the_operation_is_not_reported_as_success(self):
        """The server computes the roles array; `roles_count` is the client's only independent
        check that it applied the approved shape. A 200 carrying a count that the approved
        operation cannot produce must not be relayed as a plain success."""
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        baseline = role_decision['observed_roles'][row['person_ref']]
        client = Mock()
        # add_role against this baseline can only ever yield len(baseline) + 1.
        client.apply_role_decision.return_value = (
            200, {'outcome': 'applied', 'reused': False, 'new_revision': 1,
                  'audit_id': 'a1', 'roles_count': len(baseline) + 7})
        outcome = self.apply.apply_row(row, role_decision, 'sha', client=client)
        self.assertEqual(outcome['outcome'], 'applied_with_discrepancy')
        self.assertEqual(outcome['detail']['expected_roles_count'], len(baseline) + 1)
        self.assertEqual(outcome['detail']['server_roles_count'], len(baseline) + 7)

    def test_a_discrepancy_is_still_counted_as_applied_so_caches_are_refreshed(self):
        """A 200 means the transaction COMMITTED. Reporting that as not-applied would tell the
        operator a real canonical change never happened, leave the derived caches stale with no
        refresh, and invite a re-run. The discrepancy must be flagged separately instead."""
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        baseline = role_decision['observed_roles'][row['person_ref']]
        client = Mock()
        client.apply_role_decision.return_value = (
            200, {'outcome': 'applied', 'reused': False, 'new_revision': 1,
                  'audit_id': 'a1', 'roles_count': len(baseline) + 7})
        with patch.object(self.apply, 'ReviewerClient') as factory:
            factory.from_env.return_value = client
            result = self.apply.apply_ready(path)
        self.assertTrue(result['any_applied'], 'a committed write must never report as not-applied')
        self.assertTrue(result['any_discrepancy'])
        self.assertFalse(result['any_rejected'])

    def test_a_matching_server_roles_count_is_reported_as_applied(self):
        path = self.ready_role_decision_path()
        role_decision = json.loads(path.read_text(encoding='utf-8'))
        row = role_decision['rows'][0]
        baseline = role_decision['observed_roles'][row['person_ref']]
        client = Mock()
        client.apply_role_decision.return_value = (
            200, {'outcome': 'applied', 'reused': False, 'new_revision': 1,
                  'audit_id': 'a1', 'roles_count': len(baseline) + 1})
        outcome = self.apply.apply_row(row, role_decision, 'sha', client=client)
        self.assertEqual(outcome['outcome'], 'applied')


class ApplyRoleDecisionsScript(unittest.TestCase):
    """scripts/apply_role_decisions.py orchestrates apply + cache refresh; these tests cover
    only that orchestration (mocked apply_ready/subprocess) - the server-side idempotency
    guarantee that makes a cache-refresh-triggered re-run safe is proven for real in
    test_apply_integration.py::test_retry_same_idempotency_key_is_noop."""

    def setUp(self):
        self.script = importlib.import_module('apply_role_decisions')

    def test_cache_refresh_failure_is_distinct_from_apply_failure(self):
        with patch.object(self.script, 'apply_ready', return_value={'any_applied': True, 'any_rejected': False, 'results': []}), \
             patch.object(self.script.subprocess, 'run', return_value=Mock(returncode=1)):
            with patch('builtins.print'):
                code = self.script.main(['--role-decision', 'unused.json'])
        self.assertEqual(code, 3)

    def test_successful_apply_and_cache_refresh(self):
        with patch.object(self.script, 'apply_ready', return_value={'any_applied': True, 'any_rejected': False, 'results': []}), \
             patch.object(self.script.subprocess, 'run', return_value=Mock(returncode=0)):
            with patch('builtins.print'):
                code = self.script.main(['--role-decision', 'unused.json'])
        self.assertEqual(code, 0)

    def test_a_committed_discrepancy_still_refreshes_caches_and_exits_non_zero(self):
        """The write landed, so the caches are stale and must be rebuilt - but the operator has to
        be told, with an exit code distinct from both success and an apply failure."""
        run = Mock(return_value=Mock(returncode=0))
        with patch.object(self.script, 'apply_ready',
                          return_value={'any_applied': True, 'any_rejected': False,
                                        'any_discrepancy': True, 'results': []}), \
             patch.object(self.script.subprocess, 'run', run):
            with patch('builtins.print'):
                code = self.script.main(['--role-decision', 'unused.json'])
        self.assertEqual(code, 4)
        self.assertEqual(run.call_count, 1, 'a committed write must still refresh the caches')

    def test_nothing_applied_is_a_distinct_nonzero_code_not_silent_success(self):
        with patch.object(self.script, 'apply_ready', return_value={'any_applied': False, 'any_rejected': False, 'any_conflict': True, 'results': []}):
            with patch('builtins.print'):
                code = self.script.main(['--role-decision', 'unused.json'])
        self.assertEqual(code, 2)

    def test_a_rejected_row_is_a_distinct_nonzero_code(self):
        with patch.object(self.script, 'apply_ready', return_value={'any_applied': False, 'any_rejected': True, 'results': []}):
            with patch('builtins.print'):
                code = self.script.main(['--role-decision', 'unused.json'])
        self.assertEqual(code, 1)

    def test_second_invocation_after_cache_failure_replays_without_reapplying(self):
        """The retry path a scheduled caller would actually take after cache_refresh: failed -
        re-running this script - must not re-apply. apply_ready itself is what's idempotent
        (via the server's idempotency key, proven for real elsewhere); here we only confirm the
        script calls apply_ready fresh each time rather than caching a false 'already applied'
        locally that would mask a real second attempt."""
        calls = []
        def fake_apply_ready(path, dry_run=False):
            calls.append(path)
            return {'any_applied': True, 'any_rejected': False, 'results': [{'outcome': 'already_applied'}]}
        with patch.object(self.script, 'apply_ready', side_effect=fake_apply_ready), \
             patch.object(self.script.subprocess, 'run', return_value=Mock(returncode=0)):
            with patch('builtins.print'):
                self.script.main(['--role-decision', 'same.json'])
                self.script.main(['--role-decision', 'same.json'])
        self.assertEqual(len(calls), 2)  # each invocation re-asks the (idempotent) server, never skips it


if __name__ == '__main__':
    unittest.main()
