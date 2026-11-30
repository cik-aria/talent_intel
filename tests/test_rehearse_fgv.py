import unittest
from unittest.mock import patch
from scripts.rehearse_fgv import process_fgv, diagnose_fgv

class FgvRehearsalTests(unittest.TestCase):
    def test_non_fgv_rejected_before_binding(self):
        with patch('scripts.rehearse_fgv._bind') as bind:
            with self.assertRaisesRegex(ValueError, 'FGV'):
                process_fgv({'org_id': 'OTHER'}, {}, '.')
            bind.assert_not_called()

    @patch('scripts.rehearse_fgv.extract_fgv')
    @patch('scripts.rehearse_fgv._bind')
    def test_unverified_endpoint_rejected_before_extraction(self, bind, extract):
        with self.assertRaisesRegex(ValueError, 'verified'):
            process_fgv({'org_id': 'ORG00514', 'verification_status': 'captured_pending'}, {}, '.')
        bind.assert_not_called()
        extract.assert_not_called()

    @patch('scripts.rehearse_fgv.extract_fgv')
    @patch('scripts.rehearse_fgv._bind')
    def test_bad_evidence_rejected(self, bind, extract):
        bind.return_value = ({}, {'content': 'Actual quote', 'url': 'u', 'sha256': 'h', 'fetched_at': 't'}, 'm')
        extract.return_value = {'coverage': 'unverified', 'identity_resolution': 'pending', 'database_update': 'not_applied', 'rows': [{'identity_status': 'unresolved', 'evidence': {
            'source_url': 'u', 'sha256': 'h', 'observed_at': 't', 'source_manifest': 'm',
            'start_char': 0, 'end_char': 5, 'quote': 'WRONG', 'fields': {}}}]}
        row = {'org_id': 'ORG00514', 'verification_status': 'verified_endpoint', 'semantic_verified': True}
        with self.assertRaisesRegex(ValueError, 'quote'):
            process_fgv(row, {}, '.')

    @patch('scripts.rehearse_fgv.extract_fgv')
    @patch('scripts.rehearse_fgv._bind')
    def test_binding_failure_prevents_extraction(self, bind, extract):
        bind.side_effect = ValueError('source website mismatch')
        with self.assertRaisesRegex(ValueError, 'website'):
            process_fgv({'org_id': 'ORG00514', 'verification_status': 'verified_endpoint', 'semantic_verified': True}, {}, '.')
        extract.assert_not_called()

    @patch('scripts.rehearse_fgv.extract_fgv')
    @patch('scripts.rehearse_fgv._bind')
    def test_verified_candidates_remain_unresolved(self, bind, extract):
        content = 'Jane Example Director URL'
        bind.return_value = ({}, {'content': content, 'url': 'u', 'sha256': 'h', 'fetched_at': 't'}, 'm')
        evidence = {'source_url': 'u', 'sha256': 'h', 'observed_at': 't', 'source_manifest': 'm',
                    'start_char': 0, 'end_char': len(content), 'quote': content, 'fields': {
                        'name': {'start_char': 0, 'end_char': 12, 'quote': 'Jane Example'},
                        'position': {'start_char': 13, 'end_char': 21, 'quote': 'Director'},
                        'profile_target': {'start_char': 22, 'end_char': 25, 'quote': 'URL'}}}
        extract.return_value = {'coverage': 'unverified', 'identity_resolution': 'pending', 'database_update': 'not_applied', 'rows': [{'identity_status': 'unresolved', 'evidence': evidence}]}
        row = {'org_id': 'ORG00514', 'company_id': 'cid', 'url': 'u',
               'verification_status': 'verified_endpoint', 'semantic_verified': True}
        self.assertEqual('unresolved', process_fgv(row, {}, '.')['result']['rows'][0]['identity_status'])
        evidence['observed_at'] = 'renewed'
        with self.assertRaisesRegex(ValueError, 'source binding'):
            process_fgv(row, {}, '.')

    @patch('scripts.rehearse_fgv.extract_fgv')
    @patch('scripts.rehearse_fgv._bind')
    def test_drifted_adapter_claims_are_rejected(self, bind, extract):
        bind.return_value = ({}, {'content': 'anything'}, 'm')
        extract.return_value = {'coverage': 'complete', 'rows': []}
        row = {'org_id': 'ORG00514', 'verification_status': 'verified_endpoint', 'semantic_verified': True}
        with self.assertRaisesRegex(ValueError, 'candidate-only'):
            process_fgv(row, {}, '.')

    @patch('scripts.rehearse_fgv.process_fgv')
    def test_visibility_hold_is_reported_without_candidates(self, process):
        process.side_effect = ValueError('hidden page context')
        result = diagnose_fgv({'company_id': 'cid', 'url': 'u'}, {}, '.')
        self.assertEqual('held', result['result']['status'])
        self.assertEqual([], result['result']['rows'])
        self.assertIn('hidden page context', result['result']['reason'])
