import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, Mock
from talent_ingest import local_verification as lv, automated_etl
from talent_ingest.artifacts import save_snapshot, utc_now

class VerificationBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = patch.object(lv, 'ROOT', self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.org = {'org_id': 'ORG1', 'website': 'https://example.com'}
        self.people = {'p1': {'full_name': 'Jane Tan', 'revision': 1, 'roles': [
            {'org_id': 'ORG1', 'role_title': 'Chief Executive Officer',
             'role_category': 'executive', 'is_current': True}]}}

    def row(self, content='**Jane Tan** Chief Executive Officer', observed=None):
        observed = observed or utc_now()
        manifest = save_snapshot(self.root / 'var/ingestion', company='Example', org_id='ORG1',
            website=self.org['website'], pages=[{'url': 'https://example.com/board',
            'content': content, 'fetched_at': observed}], failures=[])
        sha = json.loads(manifest.read_text())['pages'][0]['sha256']
        return {'source_display_name': 'Jane Tan', 'source_position': 'Chief Executive Officer',
            'section': 'unverified', 'evidence': [{'source_manifest': str(manifest),
            'source_url': 'https://example.com/board', 'observed_at': observed,
            'sha256': sha, 'quote': content, 'start_char': 0, 'end_char': len(content)}]}

    def verify(self, row):
        return lv.verify_row(row, 'ORG1', self.org, self.people, lv.build_name_index(self.people), set())

    def test_empty_evidence_is_held(self):
        row = self.row(); row['evidence'] = []
        self.assertEqual(self.verify(row)['outcome'], 'held_source_quality')

    def test_unrelated_quote_is_held(self):
        self.assertEqual(self.verify(self.row('**John Other** Chief Financial Officer'))['outcome'], 'held_source_quality')

    def test_manifest_binding(self):
        for key, value in [('source_manifest', 'missing.json'), ('source_url', 'https://example.com/other'),
                           ('observed_at', '2000-01-01T00:00:00Z')]:
            with self.subTest(key=key):
                row = self.row(); row['evidence'][0][key] = value
                self.assertEqual(self.verify(row)['outcome'], 'held_source_quality')

    def test_wrong_manifest_org_is_held(self):
        row = self.row(); path = Path(row['evidence'][0]['source_manifest'])
        data = json.loads(path.read_text()); data['org_id'] = 'OTHER'
        path.write_text(json.dumps(data))
        self.assertEqual(self.verify(row)['outcome'], 'held_source_quality')

    def test_stale_capture_cannot_become_fresh_by_verification(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        self.assertEqual(self.verify(self.row(observed=old))['outcome'], 'held_source_quality')

    def test_registered_host_is_not_entity_certification(self):
        result = self.verify(self.row())
        self.assertEqual(result['outcome'], 'held_organisation_scope')
        self.assertEqual(result['reason'], 'entity_section_not_certified_by_source_adapter')

    def test_malformed_row_does_not_drop_sibling(self):
        results = lv.verify_organisation('ORG1', [None, self.row()], self.org,
            self.people, lv.build_name_index(self.people), set())
        self.assertEqual(len(results['row_results']), 2)
        self.assertEqual(results['row_results'][0]['outcome'], 'held_source_quality')

    def test_executive_director_titles_are_not_board(self):
        for title in ['Managing Director', 'Finance Director', 'Group Managing Director / CEO']:
            self.assertEqual(lv.classify_role_category(title), 'executive')

    def test_unsafe_offsets(self):
        for start in [False, -1]:
            row = self.row(); row['evidence'][0]['start_char'] = start
            self.assertFalse(lv.verify_evidence_entry(row['evidence'][0])[0])

    def test_changed_plan_is_rejected_before_network(self):
        plan = {'policy': automated_etl.POLICY, 'review_path': 'source.json',
                'pb_url': 'https://pb.example', 'operations': []}
        fresh = dict(plan, operations=[{'different': True}])
        client = Mock(url=plan['pb_url'])
        with patch.object(automated_etl, 'prepare', return_value=fresh), self.assertRaises(ValueError):
            automated_etl.execute(plan, client)
        client.apply_role_decision.assert_not_called()

    def test_stale_source_at_execution_is_rejected_before_network(self):
        plan = {'policy': automated_etl.POLICY, 'review_path': 'source.json'}
        client = Mock()
        with patch.object(automated_etl, 'prepare', side_effect=ValueError('stale source')), self.assertRaises(ValueError):
            automated_etl.execute(plan, client)
        client.apply_role_decision.assert_not_called()

    def test_unknown_secretary_title_cannot_overwrite_ceo(self):
        row = self.row('**Jane Tan** (Secretary)')
        row['source_position'] = '(Secretary)'
        self.assertEqual(self.verify(row)['outcome'], 'held_role_currency')

    def test_historical_role_cannot_be_targeted(self):
        self.people['p1']['roles'][0]['is_current'] = False
        result = self.verify(self.row())
        self.assertEqual(result['outcome'], 'held_insufficient_evidence')
        self.assertNotIn('proposed_operation', result)

    def test_execute_rejects_unverified_dict_before_writes(self):
        client = Mock(url='https://pb.example')
        with self.assertRaises(ValueError):
            automated_etl.execute({'pb_url': client.url, 'operations': []}, client)
        client.apply_role_decision.assert_not_called()

if __name__ == '__main__': unittest.main()
