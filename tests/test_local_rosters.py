import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from talent_ingest.artifacts import save_snapshot, utc_now
from talent_ingest.local_rosters import extract_local, BNM_URL

class LocalRosters(unittest.TestCase):
    def source(self, root, org='ORG00300', name='Example Person'):
        return save_snapshot(root, company='Test', org_id=org, website='https://www.bnm.gov.my', failures=[],
            pages=[{'url':BNM_URL, 'fetched_at':utc_now(), 'content':
                f'### Board Members\n\n[{name}]({BNM_URL}#bod1)\n\nChairperson\n\n## BOD details\nFormer Role'}])

    def test_bnm_extracts_exact_source_pair_without_network(self):
        with tempfile.TemporaryDirectory() as temp, patch('socket.socket', side_effect=AssertionError('network')):
            p = self.source(Path(temp))
            r = extract_local(p, 'ORG00300')
            self.assertEqual(r['status'], 'source_extracted')
            self.assertEqual(r['rows'][0]['source_position'], 'Chairperson')
            self.assertEqual(r['provider_calls'], 0)
            self.assertEqual(r['database_update'], 'not_applied')

    def test_corrupt_source_name_is_held(self):
        with tempfile.TemporaryDirectory() as temp:
            r = extract_local(self.source(Path(temp), name='Example \ufffd Person'), 'ORG00300')
            self.assertEqual(r['status'], 'held')
            self.assertEqual(r['rows'], [])

    def test_unsupported_org_never_uses_bnm_rules(self):
        with tempfile.TemporaryDirectory() as temp:
            r = extract_local(self.source(Path(temp), org='OTHER'), 'OTHER')
            self.assertNotEqual(r.get('adapter'), 'bnm-board-v1')
            self.assertNotEqual(r['status'], 'source_extracted')

    def test_identity_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, 'organisation mismatch'):
                extract_local(self.source(Path(temp)), 'WRONG')
