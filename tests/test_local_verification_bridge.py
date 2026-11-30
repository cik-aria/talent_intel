import copy
import unittest
from unittest import mock

from talent_ingest import local_verification_bridge as bridge
from talent_ingest.pocketbase import save_snapshot
import tempfile
import shutil
from pathlib import Path


def make_role(org_id, role_title, role_category='executive', **extra):
    role = {'org_id': org_id, 'role_title': role_title, 'role_category': role_category,
            'is_current': True, 'status': 'active'}
    role.update(extra)
    return role


def make_eligible_row(org_id, person_id, operation, before, after, expected_roles, expected_revision=0):
    return {
        'org_id': org_id, 'outcome': 'eligible_existing_person_role_operation',
        'candidate_person_id': person_id, 'source_display_name': 'Example Person',
        'source_position': after.get('role_title', before.get('role_title') if before else ''),
        'proposed_operation': {
            'operation': operation, 'person_id': person_id, 'org_id': org_id,
            'expected_revision': expected_revision, 'expected_roles': expected_roles,
            'before': before, 'after': after,
        },
    }


class BridgeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def snapshot(self, people=None):
        people = people or [{'id': 'person1', 'full_name': 'Example Person', 'revision': 0, 'roles': []}]
        path = save_snapshot(self.tmp, 'https://pb.example', {
            'people': people, 'organisations': [], 'deletions': []})
        from talent_ingest.pocketbase import load_snapshot
        return load_snapshot(path)

    def results(self, organisations, snapshot):
        return {'schema_version': 1, 'pb_snapshot_sha256': snapshot['sha256'],
                'organisations': organisations}


class TranslateEligibleRow(BridgeFixture):
    def test_change_title_row_produces_pb_hook_compatible_operation(self):
        snapshot = self.snapshot()
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='2026-09-15T00:00:00Z')
        self.assertEqual(kind, 'operation')
        required_fields = ['person_id', 'org_id', 'expected_revision', 'expected_roles',
                            'idempotency_key', 'operation', 'after', 'evidence_urls', 'role_decision_ref']
        for field in required_fields:
            self.assertIn(field, payload)
        self.assertEqual(payload['operation'], 'change_title')
        self.assertEqual(payload['before'], before)
        self.assertEqual(payload['after']['role_title'], 'Chairman')
        self.assertEqual(payload['evidence_urls'], ['https://org1.example/board'])
        self.assertEqual(len(payload['idempotency_key']), 64)

    def test_confirm_existing_is_unchanged_not_an_operation(self):
        role = make_role('ORG1', 'Director')
        row = make_eligible_row('ORG1', 'person1', 'confirm_existing', role, dict(role), [role])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'unchanged')

    def test_confirm_existing_with_cosmetically_different_raw_title_is_still_unchanged(self):
        # Cosmetic title differences remain confirm_existing and produce no write.
        before = make_role('ORG1', 'Chief Financial Officer')
        after = dict(before, role_title='CHIEF FINANCIAL OFFICER', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'confirm_existing', before, after, [before])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'unchanged')
        self.assertEqual(payload['person_id'], 'person1')

    def test_missing_source_profile_url_style_field_is_not_required_here(self):
        # The gap this bridges: local_verification rows never carry source_profile_url at all
        # (only a list of evidence source_urls under `after.evidence_urls`). A cleanly-shaped
        # change_title row must still translate even though that identity.review()-only field
        # is entirely absent.
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        self.assertNotIn('source_profile_url', row)
        kind, _ = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'operation')

    def test_row_missing_evidence_urls_is_held_unsupported_shape(self):
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman')  # no evidence_urls
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'held')
        self.assertEqual(payload['reason'], 'held_loader_unsupported_shape')
        self.assertIn('evidence_urls', payload['detail'])

    def test_unrelated_field_drift_is_held_not_forced_through(self):
        # A real title-change is fine (role_title/evidence_urls are the pb_hooks-allowed diff),
        # but a hypothetical row that also silently changed an unrelated field (e.g. year_from)
        # must never be forced through - pb_hooks/talent_role_apply.pb.js would reject exactly
        # this at apply time, so it must be held here instead of forwarded as an operation.
        before = make_role('ORG1', 'Director', year_from=2020)
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'], year_from=2021)
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'held')
        self.assertIn('operation_changes_unrelated_role_field:year_from', payload['detail'])

    def test_before_not_uniquely_matched_in_expected_roles_is_held(self):
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [])  # before not in expected_roles
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'held')
        self.assertIn('before_role_not_uniquely_matched_in_expected_roles', payload['detail'])

    def test_unsupported_operation_name_is_held(self):
        before = make_role('ORG1', 'Director')
        row = make_eligible_row('ORG1', 'person1', 'add_role', before, before, [before])
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'held')
        self.assertEqual(payload['reason'], 'held_loader_unsupported_shape')

    def test_non_eligible_row_is_held(self):
        row = {'org_id': 'ORG1', 'outcome': 'held_unknown_identity'}
        kind, payload = bridge.translate_eligible_row(row, pb_url='https://pb.example', observed_at='x')
        self.assertEqual(kind, 'held')


class BuildLoaderPlan(BridgeFixture):
    def test_snapshot_mismatch_raises(self):
        snapshot = self.snapshot()
        results = self.results([], snapshot)
        results['pb_snapshot_sha256'] = 'deadbeef'
        with self.assertRaises(ValueError):
            bridge.build_loader_plan(results, snapshot)

    def test_end_to_end_change_title_plan(self):
        snapshot = self.snapshot()
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        results = self.results([{'org_id': 'ORG1', 'row_results': [row]}], snapshot)
        plan = bridge.build_loader_plan(results, snapshot, observed_at='2026-09-15T00:00:00Z')
        self.assertEqual(plan['policy'], bridge.BRIDGE_POLICY)
        self.assertEqual(plan['pb_url'], 'https://pb.example')
        self.assertEqual(len(plan['operations']), 1)
        self.assertEqual(plan['unchanged'], [])
        self.assertEqual(plan['held'], [])

    def test_multiple_operations_for_same_person_are_all_held(self):
        snapshot = self.snapshot()
        before1 = make_role('ORG1', 'Director')
        after1 = dict(before1, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        before2 = make_role('ORG2', 'Member')
        after2 = dict(before2, role_title='Chief Executive Officer', evidence_urls=['https://org2.example/leaders'])
        row1 = make_eligible_row('ORG1', 'person1', 'change_title', before1, after1, [before1])
        row2 = make_eligible_row('ORG2', 'person1', 'change_title', before2, after2, [before2])
        results = self.results([
            {'org_id': 'ORG1', 'row_results': [row1]},
            {'org_id': 'ORG2', 'row_results': [row2]},
        ], snapshot)
        plan = bridge.build_loader_plan(results, snapshot)
        self.assertEqual(plan['operations'], [])
        reasons = {h['reason'] for h in plan['held']}
        self.assertIn('multiple_operations_for_person', reasons)
        self.assertEqual(sum(1 for h in plan['held'] if h.get('reason') == 'multiple_operations_for_person'), 2)

    def test_confirm_existing_goes_to_unchanged_bucket(self):
        snapshot = self.snapshot()
        role = make_role('ORG1', 'Director')
        row = make_eligible_row('ORG1', 'person1', 'confirm_existing', role, dict(role), [role])
        results = self.results([{'org_id': 'ORG1', 'row_results': [row]}], snapshot)
        plan = bridge.build_loader_plan(results, snapshot)
        self.assertEqual(plan['operations'], [])
        self.assertEqual(len(plan['unchanged']), 1)

    def test_determinism_same_input_twice_same_output(self):
        snapshot = self.snapshot()
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        results = self.results([{'org_id': 'ORG1', 'row_results': [row]}], snapshot)
        plan1 = bridge.build_loader_plan(copy.deepcopy(results), snapshot, observed_at='2026-09-15T00:00:00Z')
        plan2 = bridge.build_loader_plan(copy.deepcopy(results), snapshot, observed_at='2026-09-15T00:00:00Z')
        self.assertEqual(plan1, plan2)

    def test_no_network_or_pocketbase_write_calls(self):
        snapshot = self.snapshot()
        before = make_role('ORG1', 'Director')
        after = dict(before, role_title='Chairman', evidence_urls=['https://org1.example/board'])
        row = make_eligible_row('ORG1', 'person1', 'change_title', before, after, [before])
        results = self.results([{'org_id': 'ORG1', 'row_results': [row]}], snapshot)
        with mock.patch('requests.post', side_effect=AssertionError('no network calls allowed')), \
             mock.patch('requests.get', side_effect=AssertionError('no network calls allowed')):
            plan = bridge.build_loader_plan(results, snapshot)
            bridge.verify_only_summary(plan)
        self.assertEqual(len(plan['operations']), 1)

    def test_verify_only_summary_shape_matches_automated_etl_verify_only(self):
        snapshot = self.snapshot()
        results = self.results([], snapshot)
        plan = bridge.build_loader_plan(results, snapshot)
        summary = bridge.verify_only_summary(plan)
        self.assertEqual(summary, {'status': 'draft_not_source_certified', 'operations': 0, 'held': []})


if __name__ == '__main__':
    unittest.main()
