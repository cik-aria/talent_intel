import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone
from talent_ingest import automated_etl as etl
from talent_ingest.identity import match_rows
from jev_fixtures import evaluator, response

class AutomatedETL(unittest.TestCase):
    def setUp(self):
        self.key_patch = patch.dict('os.environ', {'TYPESAFE_API_KEY': 'test-only'})
        self.key_patch.start(); self.addCleanup(self.key_patch.stop)
        self.provider = patch('requests.post', return_value=response())
        self.provider.start(); self.addCleanup(self.provider.stop)

    def fixture(self):
        person={'id':'person1','full_name':'Example Person','revision':0,'roles':[]}
        row={'source_display_name':'Example Person','source_position':'Director','section':'board','source_profile_url':'https://example.org/person'}
        review={'org_id':'ORG1','pb_url':'https://pb.example','observed_at':'2026-09-14T00:00:00Z','company':'Example', 'proposals':match_rows([row],{'person1':person},'ORG1')}
        return review,{'person1':person}
    def test_unique_match_loads_without_approval(self):
        review,people=self.fixture()
        key, subject, fact = etl.role_inputs(review, review['proposals'][0])
        result=etl.plan_rows(review,people, {key:evaluator().evaluate(subject,'current_role',fact,'Example Person Director')})
        self.assertEqual(len(result['operations']),1)
        self.assertEqual(result['operations'][0]['operation'],'add_role')
    def test_ambiguous_identity_is_held(self):
        review,people=self.fixture();review['proposals'][0]['identity_status']='ambiguous'
        self.assertEqual(etl.plan_rows(review,people)['operations'],[])
    def test_manual_edit_is_held(self):
        review,people=self.fixture();people['person1']['is_manually_edited']=True
        self.assertEqual(etl.plan_rows(review,people)['operations'],[])
    def test_two_changes_to_same_person_are_held(self):
        review,people=self.fixture();review['proposals']*=2
        self.assertEqual(etl.plan_rows(review,people)['operations'],[])
    def test_exception_preserves_committed_outcome(self):
        client=Mock(url='https://pb.example');client.apply_role_decision.side_effect=[(200,{'reused':False}),TimeoutError('unknown')]
        plan={'policy':etl.POLICY,'review_path':'fixture.json','pb_url':client.url,'operations':[{'idempotency_key':'a'},{'idempotency_key':'b'}],'held':[]}
        with patch.object(etl, 'prepare', return_value=plan):
            result=etl.execute(plan,client)
        self.assertTrue(result['any_applied']);self.assertEqual(result['results'][1]['outcome'],'uncertain')
    def test_wrong_database_never_called(self):
        client=Mock(url='https://wrong.example')
        with self.assertRaises(ValueError):etl.execute({'pb_url':'https://pb.example','operations':[]},client)
        client.apply_role_decision.assert_not_called()
    def test_month_is_malaysian_calendar(self):
        from talent_ingest.monthly_run import month_key
        self.assertEqual(month_key(datetime(2026,9,30,18,tzinfo=timezone.utc)),'2026-10')

    def test_prepare_checks_actual_source_without_decision_files(self):
        import test_deterministic_extraction as fixtures
        from talent_ingest.pocketbase import save_snapshot
        from talent_ingest.identity import review
        fixture=fixtures.DeterministicExtraction();fixture.setUp();self.addCleanup(fixture.doCleanups)
        attempt=fixture.module.extract(fixture.snapshot(),'ORG00417')
        snapshot=save_snapshot(fixture.root/'pb','https://pb.example',{'people':[{'id':'person1','full_name':'Example Person','roles':[]}],'organisations':[],'deletions':[]})
        reconciled=review(attempt['attempt_path'],snapshot)
        plan=etl.prepare(reconciled['review_path'])
        self.assertEqual(plan['policy'],'automatic-etl-v1')
        self.assertFalse(list(fixture.root.rglob('decision.json')))
    def test_retry_required_keeps_payload_for_next_invocation(self):
        import tempfile
        from pathlib import Path
        from talent_ingest.monthly_run import get_or_create_run,run_job,pending_jobs
        with tempfile.TemporaryDirectory() as tmp:
            run=get_or_create_run(Path(tmp),[{'org_id':'ORG1','company':'Example'}])
            run_job(Path(tmp),run,'ORG1',lambda _: {'retry_required':True,'reconciliation':{'review_path':'same.json'}})
            self.assertEqual(len(pending_jobs(run)),1)
            self.assertEqual(run['jobs']['ORG1']['result']['reconciliation']['review_path'],'same.json')

    def test_expired_recovery_reads_audit_without_writes(self):
        from unittest.mock import patch
        client=Mock(url='https://pb.example')
        payload={'idempotency_key':'a'*64,'person_id':'person1'}
        response=Mock();response.json.return_value={'items':[{'person_id':'person1','outcome':'applied'}]}
        with patch('requests.get',return_value=response):
            result=etl.recover({'pb_url':client.url,'operations':[payload]},client)
        self.assertTrue(result['any_applied'])
        client.apply_role_decision.assert_not_called()
