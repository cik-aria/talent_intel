import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

class PocketBaseAuthority(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1]/'talent_ingest/pocketbase.py').exists(),'PB authority module missing')
        self.pb=importlib.import_module('talent_ingest.pocketbase')
    def collections(self):
        return {'people':[{'id':'pb_person','slug':'person','full_name':'Live PB Person','honorifics':'Datuk','roles':[],'updated':'2026-09-11 00:00:00.000Z'}],
                'organisations':[{'id':'pb_org','org_id':'ORG00417','name':'CIMB','website':'https://www.cimb.com'}], 'deletions':[]}
    def test_snapshot_uses_pb_ids_and_no_local_people(self):
        with tempfile.TemporaryDirectory() as temp:
            path=self.pb.save_snapshot(Path(temp), 'https://pb.example', self.collections())
            loaded=self.pb.load_snapshot(path)
            self.assertEqual(self.pb.people_by_id(loaded)['pb_person']['full_name'],'Live PB Person')
    def test_modified_cache_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            p=self.pb.save_snapshot(Path(temp),'https://pb.example',self.collections())
            data=json.loads(p.read_text());data['collections']['people'][0]['full_name']='Local edit';p.write_text(json.dumps(data))
            with self.assertRaises(ValueError):self.pb.load_snapshot(p)
    def test_failed_refresh_keeps_previous_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);self.pb.save_snapshot(root,'https://pb.example',self.collections())
            before={p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
            client=Mock(url='https://pb.example');client.list_records.side_effect=RuntimeError('offline')
            with self.assertRaises(RuntimeError):self.pb.refresh(root,client)
            self.assertEqual(before,{p:p.read_bytes() for p in root.rglob('*') if p.is_file()})
    def test_report_ignores_deleted_record_and_marks_origin(self):
        data=self.collections();data['deletions']=[{'id':'del','slug':'person'}]
        with tempfile.TemporaryDirectory() as temp:
            p=self.pb.save_snapshot(Path(temp),'https://pb.example',data)
            report=self.pb.report_data(self.pb.load_snapshot(p))
            self.assertEqual(report['people'],[])
            self.assertEqual(report['_cache']['authority'],'pocketbase')
    def test_partial_pagination_rejected(self):
        client=self.pb.Client('https://pb.example',token='test')
        client.get_json=Mock(side_effect=[{'page':1,'totalPages':2,'totalItems':2,'items':[{'id':'one'}]},RuntimeError('page two failed')])
        with self.assertRaises(RuntimeError):client.list_records('people')

    def test_reader_never_falls_back_to_profile_files(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
        from lib import pb_reader
        with patch.object(pb_reader.Client,'from_env',side_effect=RuntimeError('offline')), \
             patch.object(pb_reader,'load_people_from_json',side_effect=AssertionError('fallback')):
            with self.assertRaisesRegex(RuntimeError,'offline'):pb_reader.fetch_all_people()
    def test_failed_report_refresh_preserves_last_report(self):
        import build_data
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'data.json';output.write_text('last known cache')
            with patch.object(build_data,'refresh',side_effect=RuntimeError('offline')):
                with self.assertRaises(RuntimeError):build_data.main(['--output',str(output)])
            self.assertEqual(output.read_text(),'last known cache')
    def test_local_directory_cannot_be_identity_authority(self):
        import test_deterministic_extraction as fixtures
        from talent_ingest.identity import review
        fixture=fixtures.DeterministicExtraction();fixture.setUp();self.addCleanup(fixture.doCleanups)
        extraction=fixture.module.extract(fixture.snapshot(),'ORG00417')
        with self.assertRaisesRegex(ValueError,'PocketBase snapshot'):
            review(extraction['attempt_path'],fixture.root,dry_run=True)
    def test_legacy_review_is_invalid_for_decisions(self):
        from talent_ingest.decisions import validated_review
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'review.json';p.write_text(json.dumps({'people_directory':temp}))
            with self.assertRaisesRegex(ValueError,'legacy'):validated_review(p)
    def test_report_input_cannot_be_imported_to_pocketbase(self):
        import subprocess,sys
        root=Path(__file__).resolve().parents[1]
        run=subprocess.run([sys.executable,str(root/'scripts'/'sync_to_pb.py')],cwd=root,capture_output=True,text=True)
        self.assertNotEqual(run.returncode,0)
        self.assertIn('Disabled: report caches',run.stderr)

    def test_dataset_publisher_rejects_unproven_local_json(self):
        self.assertTrue((Path(__file__).resolve().parents[1]/'talent_ingest/report_cache.py').exists(),'cache publisher missing')
        from talent_ingest.report_cache import publish
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'var'/'report_cache').mkdir(parents=True)
            for name in ['relationships_graph','succession','pathways']:
                (root/'var'/'report_cache'/(name+'.json')).write_text('{}')
            client=Mock(url='https://pb.example',token='test')
            with self.assertRaises(ValueError):publish(root,client)
            client.get_json.assert_not_called()

    def test_publisher_writes_only_derived_dataset_collection(self):
        from talent_ingest.report_cache import publish,write_dataset,KEYS
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);data=self.collections()
            snapshot=self.pb.load_snapshot(self.pb.save_snapshot(root/'cache','https://pb.example',data))
            report=self.pb.report_data(snapshot)
            for key in KEYS:write_dataset(root/'var'/'report_cache'/(key+'.json'),{'value':key},report)
            client=Mock(url='https://pb.example',token='test');client.list_records.side_effect=lambda name:data[name]
            client.get_json.return_value={'totalPages':1,'items':[{'id':key,'key':key} for key in KEYS]}
            with patch('requests.patch',return_value=Mock(status_code=200)) as patch_request,patch('requests.post') as post:
                result=publish(root,client)
                self.assertEqual(result['canonical_records_written'],0)
                self.assertEqual(patch_request.call_count,len(KEYS));post.assert_not_called()
                self.assertTrue(all('/api/collections/site_datasets/records/' in call.args[0] for call in patch_request.call_args_list))
    def test_review_pins_snapshot_when_latest_pointer_refreshes(self):
        import test_review_decisions as fixtures
        from pb_fixtures import from_people
        fixture=fixtures.ReviewDecisions();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.assertEqual(Path(fixture.review['pb_snapshot']).name,'snapshot.json')
        from_people(fixture.root/'people')
        self.assertTrue(fixture.module.make_template(fixture.review_path)['decisions'])

    def test_csv_export_preserves_namesake_database_ids(self):
        from scripts.build_csvs import assign_person_ids, assign_role_ids
        records=[(Path(pid), {'id':pid,'full_name':'Same Name','roles':[{}]}) for pid in ['personA','personB']]
        ids=assign_person_ids(records)
        self.assertEqual(ids,{'personA':'personA','personB':'personB'})
        self.assertEqual({r['_person_id'] for r in assign_role_ids(records,ids)},set(ids))

if __name__=='__main__':unittest.main()
