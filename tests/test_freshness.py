from datetime import timedelta
import importlib.util
import unittest
import test_source_registry as sources
NOW = sources.NOW


class FreshnessTests(unittest.TestCase):
    setUp = sources.SourceRegistryTests.setUp
    service = sources.SourceRegistryTests.service
    endpoint = sources.SourceRegistryTests.endpoint
    capture = sources.SourceRegistryTests.capture
    claim = sources.SourceRegistryTests.claim
    def fresh(self):
        self.assertIsNotNone(importlib.util.find_spec('talent_ingest.freshness'), 'Freshness policy missing')
        from talent_ingest.freshness import renew, status, due_at
        return renew, status, due_at

    def evidence(self, observed=NOW):
        service = self.service(); endpoint = self.endpoint(service)
        capture = self.capture(service, endpoint, observed)
        return service, service.certify(capture['id'], self.claim(), now=NOW)

    def test_cached_replay_never_extends_and_stale_capture_cannot_renew(self):
        renew, status, due = self.fresh(); service, evidence = self.evidence()
        first = renew(service, evidence['id'], now=NOW)
        again = renew(service, evidence['id'], now=NOW+timedelta(hours=3))
        self.assertEqual(first, again)
        self.assertEqual(len(self.client.tables['fact_verifications']), 1)
        with self.assertRaises(ValueError): renew(service, evidence['id'], now=NOW+timedelta(hours=25))
        self.assertEqual(status([first], self.claim()['target'], 'role_title', 'Chairperson', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'current')
        self.assertEqual(due(first, target_record=self.client.tables['person_history']['history00000001']), NOW+timedelta(days=25))
        self.assertEqual(status([first], self.claim()['target'], 'role_title', 'Chairperson', now=NOW+timedelta(days=30), target_record=self.client.tables['person_history']['history00000001']), 'needs_refresh')

    def test_changed_value_cannot_reuse_old_verification(self):
        renew, status, _ = self.fresh(); service, evidence = self.evidence()
        record = renew(service, evidence['id'], now=NOW)
        self.client.tables['person_history']['history00000001']['role_title'] = 'CEO'
        with self.assertRaises(ValueError): renew(service, evidence['id'], now=NOW)
        self.assertEqual(status([record], self.claim()['target'], 'role_title', 'CEO', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'unverified')
        self.assertEqual(status([record], {'history':'other0000000001'}, 'role_title', 'Chairperson', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'unverified')

    def test_future_and_conflicting_verifications_fail_closed(self):
        renew, status, _ = self.fresh(); service, evidence = self.evidence()
        row = renew(service, evidence['id'], now=NOW)
        self.assertEqual(status([{**row, 'verified_at': (NOW+timedelta(seconds=1)).isoformat()}], self.claim()['target'], 'role_title', 'Chairperson', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'unverified')
        conflict = {**row, 'outcome':'disputed'}
        self.assertEqual(status([row, conflict], self.claim()['target'], 'role_title', 'Chairperson', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'disputed')

    def test_changed_subject_invalidates_existing_display_verification(self):
        renew, status, due = self.fresh(); service, evidence = self.evidence()
        row = renew(service, evidence['id'], now=NOW)
        target = self.client.tables['person_history']['history00000001']
        target['person'] = 'other0000000001'
        self.assertEqual(status([row], self.claim()['target'], 'role_title', 'Chairperson', now=NOW, target_record=target), 'unverified')
        self.assertIsNone(due(row, target_record=target))

    def test_historical_fact_has_no_expiry(self):
        renew, status, due = self.fresh(); service = self.service(); endpoint = self.endpoint(service, purpose='annual_report')
        service.certifiers['synthetic:v1'] = lambda e,s,c,q: q == {**self.claim(), 'fact_kind':'historical'}
        capture = self.capture(service, endpoint)
        evidence = service.certify(capture['id'], {**self.claim(), 'fact_kind':'historical'}, now=NOW)
        row = renew(service, evidence['id'], now=NOW)
        self.assertEqual(row['valid_until'], ''); self.assertIsNone(due(row, target_record=self.client.tables['person_history']['history00000001']))
        self.assertEqual(status([row], self.claim()['target'], 'role_title', 'Chairperson', now=NOW+timedelta(days=90), fact_kind='historical', target_record=self.client.tables['person_history']['history00000001']), 'verified_historical')
        self.assertEqual(status([row], self.claim()['target'], 'role_title', 'Chairperson', now=NOW, target_record=self.client.tables['person_history']['history00000001']), 'unverified')

if __name__ == '__main__': unittest.main()
