"""Regression tests for scripts/process_captured.py's per-organisation isolation and
manifest-selection logic. These guard the two failure modes found during the held-organisation
audit: a bug in one org's extraction crashing the whole batch, and a newer failed/partial
re-capture attempt silently shadowing an older good fetch."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import save_snapshot, utc_now
from talent_ingest.local_rosters import BNM_URL
import importlib
process_captured = importlib.import_module('scripts.process_captured') if (ROOT / 'scripts' / '__init__.py').exists() else None
if process_captured is None:
    sys.path.insert(0, str(ROOT / 'scripts'))
    import process_captured  # noqa: E402


def bnm_snapshot(repo_root, org_id, name='Example Person'):
    """save_snapshot writes under <ingestion_root>/{blobs,runs}; process_captured.process globs
    <repo_root>/var/ingestion/runs, so the ingestion root under a test's throwaway repo_root must
    be <repo_root>/var/ingestion, matching the real repo layout."""
    return save_snapshot(repo_root / 'var' / 'ingestion', company='Test', org_id=org_id,
        website='https://www.bnm.gov.my', failures=[],
        pages=[{'url': BNM_URL, 'fetched_at': utc_now(), 'content':
            f'### Board Members\n\n[{name}]({BNM_URL}#bod1)\n\nChairperson\n\n## BOD details\nFormer Role'}])


class ProcessCaptured(unittest.TestCase):
    def test_one_bad_organisation_does_not_block_others(self):
        """A org whose extraction raises something other than ValueError/OSError/KeyError (e.g.
        a hypothetical adapter bug) must be held, not crash the batch - the other org in the same
        run must still be processed."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bnm_snapshot(root, 'ORG00300')  # supported BNM adapter path
            bnm_snapshot(root, 'BROKEN')     # not BNM's org id -> falls through to generic templates
            with patch('talent_ingest.roster_templates.extract_templates', side_effect=TypeError('boom')):
                summary = process_captured.process(root, {'ORG00300', 'BROKEN'})
            by_org = {r['org_id']: r for r in summary['results']}
            self.assertEqual(summary['organisations'], 2)
            self.assertEqual(by_org['ORG00300']['status'], 'source_extracted')
            self.assertEqual(by_org['BROKEN']['status'], 'held')
            self.assertIn('TypeError', by_org['BROKEN']['reason'])

    def test_newer_failed_manifest_does_not_shadow_older_fetched_one(self):
        """If a later re-capture attempt for an org fails (status != 'fetched'), the org must
        still be extracted from its earlier successful fetch, not dropped entirely."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            good_path = bnm_snapshot(root, 'ORG00300')
            # Simulate a later failed re-capture: same org_id, status 'failed', newer created_at.
            import json
            bad_manifest = {
                'schema_version': 1, 'run_id': 'zzz-newer-failed', 'created_at': '2099-01-01T00:00:00Z',
                'company': 'Test', 'org_id': 'ORG00300', 'website': 'https://www.bnm.gov.my',
                'status': 'failed', 'coverage': 'unverified', 'pages': [],
                'failures': [{'stage': 'capture', 'error': 'timeout'}],
            }
            bad_path = root / 'var' / 'ingestion' / 'runs' / 'zzz-newer-failed' / 'manifest.json'
            bad_path.parent.mkdir(parents=True)
            bad_path.write_text(json.dumps(bad_manifest), encoding='utf-8')

            summary = process_captured.process(root, {'ORG00300'})
            self.assertEqual(summary['organisations'], 1)
            self.assertEqual(summary['results'][0]['status'], 'source_extracted')


if __name__ == '__main__':
    unittest.main()
