"""Official CIMB data adapter: no live requests in tests."""
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

class CimbCapture(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1]/'talent_ingest/cimb.py').exists(), 'CIMB adapter missing')
        self.adapter=importlib.import_module('talent_ingest.cimb')
    def data(self):
        def row(name,section,group):
            return {'title':name,'label':'Director' if section=='board-of-directors' else 'Group CFO',
                    'path':f'https://www.cimb.com/en/who-we-are/leadership/{section}/{group}/person.html'}
        return [
          {'value':'board-of-directors','list':[
            {'value':'cimb-group','directors':[row('Group Person','board-of-directors','cimb-group')]},
            {'value':'cimb-bank-berhad','directors':[row('Subsidiary Person','board-of-directors','cimb-bank-berhad')]}]},
          {'value':'senior-management-team','list':[{'value':'senior-management-team','directors':[
            row('Management Person','senior-management-team','senior-management-team')]}]}]
    def test_selects_both_sections_without_subsidiary_boards(self):
        rows=self.adapter.select_rows(self.data())
        self.assertEqual([r['full_name'] for r in rows],['Group Person','Management Person'])
        self.assertEqual([r['section'] for r in rows],['board','management'])
    def test_missing_or_empty_management_fails(self):
        for data in (self.data()[:1],self.data()):
            if len(data)==2: data[1]['list'][0]['directors']=[]
            with self.assertRaises(ValueError): self.adapter.select_rows(data)
    def test_wrong_entity_profile_rejected(self):
        data=self.data();data[0]['list'][0]['directors'][0]['path']='https://www.cimb.com/en/who-we-are/leadership/board-of-directors/cimb-bank-berhad/wrong.html'
        with self.assertRaises(ValueError): self.adapter.select_rows(data)
    def test_discovers_only_declared_same_origin_endpoint(self):
        endpoint='https://www.cimb.com/en/who-we-are/leadership/_jcr_content/root/director.list'
        html=f'<div data-component="director-listing" data-service-url="{endpoint}"></div>'
        self.assertEqual(self.adapter.discover_endpoint(html),endpoint)
        with self.assertRaises(ValueError): self.adapter.discover_endpoint(html.replace('www.cimb.com','evil.test'))
    def test_live_boundary_keeps_raw_evidence_and_two_selected_pages(self):
        endpoint='https://www.cimb.com/en/who-we-are/leadership/_jcr_content/root/director.list'
        responses=[Mock(status_code=200,content=f'<div data-component="director-listing" data-service-url="{endpoint}"></div>'.encode()),
                   Mock(status_code=200,content=json.dumps(self.data()).encode())]
        with tempfile.TemporaryDirectory() as temp, patch('requests.get',side_effect=responses) as get:
            capture=self.adapter.capture(Path(temp),'Example','ORG00417')
            self.assertEqual(len(capture['pages']),2)
            self.assertTrue(Path(capture['raw_manifest']).exists())
            self.assertNotIn('Subsidiary Person',''.join(p['content'] for p in capture['pages']))
            self.assertEqual(get.call_count,2)
            self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_registered_capture_skips_paid_discovery(self):
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
        import bulk_scrape_rosters as bulk
        from talent_ingest.artifacts import utc_now
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(bulk,'OUT_DIR',Path(temp)/'latest'), patch.object(bulk,'SNAPSHOT_DIR',Path(temp)/'sources'), \
             patch.object(bulk,'_fc_map',side_effect=AssertionError('paid discovery')), \
             patch.object(self.adapter,'capture',return_value={'pages':[{'url':'https://www.cimb.com/feed#board',
                 'content':'Group Person','fetched_at':utc_now()}], 'raw_manifest':'raw', 'endpoint':'https://www.cimb.com/feed'}):
            result=bulk.process_one('CIMB Group Holdings Berhad','https://www.cimb.com','ORG00417')
            self.assertEqual(result['status'],'fetched')
            self.assertEqual(result['adapter'],'cimb-leadership-v1')
            self.assertEqual(result['raw_manifest'],'raw')

    def test_audit_detects_missing_and_changed_source_rows(self):
        expected=[{'full_name':'Datuk Example Person','position':'Group CFO','section':'management','profile_url':'https://www.cimb.com/p'},
                  {'full_name':'Other Person','position':'Director','section':'board','profile_url':'https://www.cimb.com/q'}]
        pages=[{'content':json.dumps({'adapter':'cimb-leadership-v1','rows':expected})}]
        result=[{'full_name':'Example Person','honorifics':'Datuk','position':'Group CEO','section':'management'}]
        issues=self.adapter.audit_roster(result,pages)
        self.assertTrue(any('position' in issue for issue in issues))
        self.assertTrue(any('missing' in issue for issue in issues))
    def test_audit_accepts_exact_roles_and_separate_honorific(self):
        row={'full_name':'Datuk Example Person','position':'Group CFO','section':'management'}
        pages=[{'content':json.dumps({'adapter':'cimb-leadership-v1','rows':[row]})}]
        result=[dict(row,full_name='Example Person',honorifics='Datuk')]
        self.assertEqual(self.adapter.audit_roster(result,pages),[])

    def test_audit_rejects_duplicated_honorific_and_wrong_independence(self):
        source={"full_name":"Datuk Example Person","position":"Independent Director","section":"board"}
        pages=[{"content":json.dumps({"adapter":"cimb-leadership-v1","rows":[source]})}]
        duplicate=dict(source,honorifics="Datuk",is_independent=True)
        self.assertTrue(self.adapter.audit_roster([duplicate],pages))
        wrong=dict(source,full_name="Example Person",honorifics="Datuk",is_independent=False)
        self.assertTrue(any("independence" in issue for issue in self.adapter.audit_roster([wrong],pages)))

if __name__=='__main__': unittest.main()
