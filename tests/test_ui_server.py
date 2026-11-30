import unittest
import threading
import tempfile
from pathlib import Path
import requests
import test_relational_editor_contract as editor
from talent_ingest.ui_server import create_server

class UiServerTests(unittest.TestCase):
    _user=editor.ManualEditorContractTests._user
    def setUp(self):
        editor.ManualEditorContractTests.setUp(self)
        self.server=create_server(self.pb.client,Path(self.pb.root)/'ui-cache',port=0)
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.url='http://127.0.0.1:'+str(self.server.server_port)
    def get(self,path,actor=None):
        return requests.get(self.url+path,headers={'Authorization':'Bearer '+actor['token']} if actor else {},timeout=10)
    def test_private_projection_requires_named_user_and_static_json_denied(self):
        self.assertEqual(self.get('/api/ui/v1/projection').status_code,401)
        self.assertEqual(self.get('/data.json').status_code,404)
        self.assertEqual(self.get('/api/ui/v1/projection',{'token':self.pb.token}).status_code,401)
        r=self.get('/api/ui/v1/projection',self.viewer);self.assertEqual(r.status_code,200,r.text)
        d=r.json();self.assertEqual(d['account_id'],self.viewer['id']);self.assertEqual(d['operations']['status'],'forbidden')
        self.assertEqual(len(d['generation_id']),64);self.assertEqual(d['datasets']['source_health'],[])
        self.assertIn('no-store',r.headers['Cache-Control'])
    def test_session_admin_projection_and_unknown_run_status(self):
        self.assertEqual(self.get('/api/ui/v1/session',self.admin).json()['role'],'admin')
        r=self.get('/api/ui/v1/projection',self.admin);self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['operations']['status'],'unavailable')
        self.assertNotIn('sources',r.json()['datasets'])
    def test_manual_proxy_and_no_legacy_api(self):
        body=editor.ManualEditorContractTests.body(self)
        r=requests.post(self.url+'/api/ui/v1/manual-edit',json=body,headers={'Authorization':'Bearer '+self.admin['token']},timeout=10)
        self.assertEqual(r.status_code,200,r.text)
        fresh=self.get('/api/ui/v1/projection',self.admin).json()
        self.assertEqual(fresh['datasets']['people'][0]['revision'],1)
        # A manual edit gets no source-verification renewal, so the field has no fact at all now.
        self.assertNotIn('full_name',fresh['datasets']['people'][0]['facts'])
        self.assertEqual(requests.post(self.url+'/admin-api/role-decisions/apply',json={},timeout=5).status_code,404)
    def test_revoked_role_and_bad_host(self):
        h={'Authorization':'Bearer '+self.admin['token'],'Host':'evil.example'}
        self.assertEqual(requests.get(self.url+'/api/ui/v1/projection',headers=h,timeout=5).status_code,403)
        self.pb.client.request('PATCH','/api/collections/users/records/'+self.admin['id'],{'role':'disabled'})
        self.assertEqual(self.get('/api/ui/v1/projection',self.admin).status_code,401)

    def test_real_runner_checkpoint_location_and_pending_scope(self):
        from talent_ingest.update_run import get_or_create_run
        from test_update_run import make_plan
        jobs=self.pb.root/'jobs'
        get_or_create_run(jobs,make_plan(),mode='verify')
        self.server.application.jobs_root=jobs
        r=self.get('/api/ui/v1/projection',self.admin)
        self.assertEqual(r.status_code,200,r.text)
        runs=r.json()['operations']['runs']
        self.assertEqual(len(runs),1)
        self.assertEqual(runs[0]['total_companies'],2)
        self.assertEqual(runs[0]['pending'],2)
        self.assertIsNone(runs[0]['spend'])
