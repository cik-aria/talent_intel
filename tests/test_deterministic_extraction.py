"""Deterministic extraction must reproduce raw official data without provider calls."""
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from talent_ingest.artifacts import save_snapshot

ROOT=Path(__file__).resolve().parents[1]
ENDPOINT='https://www.cimb.com/en/who-we-are/leadership/_jcr_content/root/director.list'
PAGE='https://www.cimb.com/en/who-we-are/leadership.html'

class DeterministicExtraction(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT/'talent_ingest/deterministic.py').exists(),'deterministic extractor missing')
        self.module=importlib.import_module('talent_ingest.deterministic')
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.now=datetime.now(timezone.utc).isoformat()
    def snapshot(self, mutate=False, raw_override=None):
        from talent_ingest.cimb import select_rows
        data=[]
        for sid,gid,name,label in [('board-of-directors','cimb-group','YM Tengku Dato’ Sri Example Person','Independent Director'),
                                   ('senior-management-team','senior-management-team','Management Person','Group CFO')]:
            data.append({'value':sid,'list':[{'value':gid,'directors':[{'title':name,'label':label,
                'path':f'https://www.cimb.com/en/who-we-are/leadership/{sid}/{gid}/person.html'}]}]})
        raw=save_snapshot(self.root,company='CIMB',org_id='ORG00417',website=PAGE,failures=[],pages=[
            {'url':PAGE,'content':f'<div data-component="director-listing" data-service-url="{ENDPOINT}"></div>','fetched_at':self.now},
            {'url':ENDPOINT,'content':json.dumps(data),'fetched_at':self.now}])
        rows=select_rows(data);pages=[]
        if mutate:rows[1]['position']='Fabricated CEO'
        for section in ['board','management']:
            doc={'adapter':'cimb-leadership-v1','org_id':'ORG00417','section':section,
                 'source_url':ENDPOINT,'raw_manifest':str(raw_override or raw),'rows':[r for r in rows if r['section']==section]}
            pages.append({'url':ENDPOINT+'#'+section,'fetched_at':self.now,'content':json.dumps(doc)})
        return save_snapshot(self.root,company='CIMB',org_id='ORG00417',website=PAGE,pages=pages,failures=[])
    def test_preserves_display_names_roles_and_evidence(self):
        result=self.module.extract(self.snapshot(),'ORG00417',dry_run=True)
        self.assertEqual(result['rows'][0]['source_display_name'],'YM Tengku Dato’ Sri Example Person')
        self.assertEqual(result['rows'][1]['source_position'],'Group CFO')
        self.assertEqual(result['review_status'],'required')
        self.assertEqual(result['extraction_cost_usd'],0)
        self.assertTrue(result['rows'][0]['evidence']['raw_sha256'])
        self.assertNotIn('person_id',result['rows'][0])
    def test_modified_selected_rows_rejected_against_raw(self):
        with self.assertRaisesRegex(ValueError,'raw'):
            self.module.extract(self.snapshot(mutate=True),'ORG00417',dry_run=True)
    def test_wrong_org_rejected(self):
        with self.assertRaises(ValueError):self.module.extract(self.snapshot(),'OTHER',dry_run=True)
    def test_dry_run_never_writes(self):
        manifest=self.snapshot();before={p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.module.extract(manifest,'ORG00417',dry_run=True)
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
    def test_attempts_distinct_with_stable_fingerprint(self):
        manifest=self.snapshot()
        first=self.module.extract(manifest,'ORG00417');second=self.module.extract(manifest,'ORG00417')
        self.assertNotEqual(first['attempt_path'],second['attempt_path'])
        self.assertEqual(first['content_fingerprint'],second['content_fingerprint'])
        self.assertTrue(Path(first['attempt_path']).exists())
    def test_cli_without_site_packages(self):
        run=subprocess.run([sys.executable,'-S','-B','-m','talent_ingest.cli','extract','--org','ORG00417',
             '--manifest',str(self.snapshot()),'--offline','--dry-run'],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertEqual(json.loads(run.stdout)['method'],'deterministic')

    def test_stale_evidence_fails_and_records_attempt(self):
        self.now='2020-01-01T00:00:00+00:00'
        with self.assertRaisesRegex(ValueError,'stale'):
            self.module.extract(self.snapshot(),'ORG00417')
        attempts=list((self.root/'extractions').glob('*/attempt.json'))
        self.assertEqual(len(attempts),1)
        self.assertEqual(json.loads(attempts[0].read_text(encoding='utf-8'))['status'],'failed')
    def test_raw_blob_corruption_is_rejected(self):
        manifest=self.snapshot()
        selected=json.loads(manifest.read_text(encoding='utf-8'))
        page=json.loads((self.root/'blobs'/selected['pages'][0]['sha256']/'document.md').read_text(encoding='utf-8'))
        raw=json.loads(Path(page['raw_manifest']).read_text(encoding='utf-8'))
        (self.root/'blobs'/raw['pages'][1]['sha256']/'document.md').write_text('tampered',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'hash'):
            self.module.extract(manifest,'ORG00417',dry_run=True)

    def test_shallow_raw_reference_has_controlled_validation_error(self):
        manifest=self.snapshot(raw_override=self.root.anchor)
        with self.assertRaises(ValueError):
            self.module.extract(manifest,'ORG00417',dry_run=True)

if __name__=='__main__':unittest.main()
