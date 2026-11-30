import importlib
import json
from pathlib import Path
import unittest
import test_deterministic_extraction as fixtures
from talent_ingest.identity import review

class ReviewDecisions(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1]/'talent_ingest/decisions.py').exists(),'decision stage missing')
        self.module=importlib.import_module('talent_ingest.decisions')
        self.fixture=fixtures.DeterministicExtraction();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root
        extraction=self.fixture.module.extract(self.fixture.snapshot(),'ORG00417')
        people=self.root/'people';people.mkdir()
        (people/'person.json').write_text(json.dumps({'full_name':'Example Person','roles':[]}),encoding='utf-8')
        from pb_fixtures import from_people
        self.pb_cache=from_people(people)
        self.review=review(extraction['attempt_path'],self.pb_cache)
        self.review_path=Path(self.review['review_path'])
    def template(self):return self.module.make_template(self.review_path)
    def save(self,spec):
        p=self.root/'input.json';p.write_text(json.dumps(spec),encoding='utf-8');return p
    def test_pending_template_is_not_approval(self):
        spec=self.template();result=self.module.record(self.save(spec),dry_run=True)
        self.assertEqual(result['status'],'pending_review');self.assertEqual(result['confirmed_aliases'],[])
        self.assertEqual(result['database_update'],'not_applied')
    def test_confirmation_requires_named_reviewer_and_evidence(self):
        spec=self.template();spec['decisions'][0].update(disposition='confirm_identity',person_ref='person')
        with self.assertRaises(ValueError):self.module.record(self.save(spec),dry_run=True)
    def test_confirmation_retained_separately_from_profile(self):
        spec=self.template();spec['reviewer']='Test Reviewer'
        spec['decisions'][0].update(disposition='confirm_identity',person_ref='person',rationale='Manual evidence review',evidence_urls=['https://www.cimb.com/profile'])
        before=(self.root/'people'/'person.json').read_bytes()
        result=self.module.record(self.save(spec))
        self.assertEqual(len(result['confirmed_aliases']),1)
        self.assertEqual(result['confirmed_aliases'][0]['org_id'],'ORG00417')
        self.assertEqual((self.root/'people'/'person.json').read_bytes(),before)
        self.assertTrue(Path(result['decision_path']).exists())
    def test_changed_people_baseline_rejected(self):
        spec=self.template();p=self.root/'people'/'person.json'
        p.write_text(json.dumps({'full_name':'Changed Person','roles':[]}),encoding='utf-8')
        from pb_fixtures import from_people
        from_people(self.root/'people')
        from unittest.mock import patch,Mock
        with patch('talent_ingest.pocketbase.Client.from_env',return_value=Mock(url='https://pb.example')),patch('talent_ingest.pocketbase.refresh',return_value=self.pb_cache):
            with self.assertRaisesRegex(ValueError,'baseline|review'):self.module.record(self.save(spec),dry_run=True,live_check=True)
    def test_missing_row_decision_rejected(self):
        spec=self.template();spec['decisions'].pop()
        with self.assertRaises(ValueError):self.module.record(self.save(spec),dry_run=True)
    def test_news_failure_cannot_be_marked_completed(self):
        from talent_ingest.artifacts import utc_now
        spec=self.template();spec['reviewer']='Test Reviewer'
        p=self.root/'news.json';p.write_text(json.dumps({'status':'failed','query':'CIMB','checked_at':utc_now(),
            'window_days':180,'completed_languages':[],'errors':['timeout'],'items':[]}),encoding='utf-8')
        import hashlib
        spec['checks']['news'].update(status='completed',artifact_path=str(p),artifact_sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
            query='CIMB',note='Reviewed for this organisation')
        with self.assertRaisesRegex(ValueError,'news'):self.module.record(self.save(spec),dry_run=True)

    def completed_spec(self):
        from talent_ingest.artifacts import utc_now
        import hashlib
        spec=self.template();spec['reviewer']='Test Reviewer'
        for decision in spec['decisions']:decision.update(disposition='reject',rationale='Excluded after manual review')
        spec['checks']['status'].update(status='completed',checked_at=utc_now(),note='Organisation status checked',evidence_urls=['https://www.cimb.com/'])
        p=self.root/'news.json';p.write_text(json.dumps({'status':'success_empty','query':'CIMB','checked_at':utc_now(),
            'window_days':180,'completed_languages':['en','ms'],'errors':[],'items':[]}),encoding='utf-8')
        spec['checks']['news'].update(status='completed',artifact_path=str(p),artifact_sha256=hashlib.sha256(p.read_bytes()).hexdigest(),query='CIMB',note='Reviewed relevance to CIMB')
        return spec
    def test_completed_checks_only_advance_to_role_review(self):
        result=self.module.record(self.save(self.completed_spec()),dry_run=True)
        self.assertEqual(result['status'],'pending_live_recheck')
        self.assertEqual(result['pb_recheck'],'not_performed')
        self.assertEqual(result['role_approval'],'pending')
        self.assertEqual(result['database_update'],'not_applied')
        self.assertEqual(result['news_evidence']['artifact']['status'],'success_empty')
    def test_dry_run_is_read_only(self):
        path=self.save(self.template());before={p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.module.record(path,dry_run=True)
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
    def test_stale_news_rejected_even_with_matching_hash(self):
        import hashlib
        spec=self.completed_spec();p=Path(spec['checks']['news']['artifact_path']);news=json.loads(p.read_text(encoding='utf-8'))
        news['checked_at']='2020-01-01T00:00:00Z';p.write_text(json.dumps(news),encoding='utf-8')
        spec['checks']['news']['artifact_sha256']=hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError,'stale'):self.module.record(self.save(spec),dry_run=True)
    def test_new_person_record_invalidates_candidate_baseline(self):
        spec=self.template();(self.root/'people'/'new.json').write_text(json.dumps({'full_name':'New Person','roles':[]}),encoding='utf-8')
        from pb_fixtures import from_people
        from_people(self.root/'people')
        from pb_fixtures import from_people
        from_people(self.root/'people')
        from unittest.mock import patch,Mock
        with patch('talent_ingest.pocketbase.Client.from_env',return_value=Mock(url='https://pb.example')),patch('talent_ingest.pocketbase.refresh',return_value=self.pb_cache):
            with self.assertRaisesRegex(ValueError,'baseline|review'):self.module.record(self.save(spec),dry_run=True,live_check=True)

    def test_malformed_news_entries_and_missing_error_state_rejected(self):
        import hashlib
        for malformed_items in (True,False):
            spec=self.completed_spec();p=Path(spec['checks']['news']['artifact_path']);news=json.loads(p.read_text(encoding='utf-8'))
            if malformed_items:news.update(status='success_with_results',items=[{}])
            else:news.pop('errors')
            p.write_text(json.dumps(news),encoding='utf-8');spec['checks']['news']['artifact_sha256']=hashlib.sha256(p.read_bytes()).hexdigest()
            with self.subTest(malformed_items=malformed_items),self.assertRaises(ValueError):
                self.module.record(self.save(spec),dry_run=True)

    def test_malformed_check_objects_are_validation_errors(self):
        for checks in ([],{'status':None,'news':None}):
            spec=self.template();spec['checks']=checks
            with self.subTest(checks=checks),self.assertRaises(ValueError):self.module.record(self.save(spec),dry_run=True)

if __name__=='__main__':unittest.main()
