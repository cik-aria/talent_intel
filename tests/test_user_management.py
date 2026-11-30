"""User-management security contracts on disposable PocketBase 0.22.14 only."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import unittest

import requests

from tests.relational_fixture import DEFAULT_BINARY, Fixture

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'Synthetic9_account_password!'
NEW_PASSWORD = 'Synthetic9_replacement_password!'
SAFE_FIELDS = {'id','name','email','username','role','verified','created','updated','is_self','is_service'}


@unittest.skipUnless(Path(os.getenv('TALENT_RELATIONAL_PB_BINARY', str(DEFAULT_BINARY))).is_file(),
                     'PocketBase 0.22.14 fixture binary required')
class UserManagementTests(unittest.TestCase):
    def setUp(self):
        hook = ROOT/'pb_hooks/talent_users.pb.js'
        self.fixture = Fixture(hooks=hook if hook.exists() else None)
        self.addCleanup(self.fixture.close)
        if self._testMethodName == 'test_coexists_with_existing_hooks':
            self.fixture.close()
            for name in ['talent_role_apply.pb.js','talent_entity_apply.pb.js']:
                shutil.copy2(ROOT/'pb_hooks'/name,self.fixture.hooks/name)
            self.fixture.start()
        helper = ROOT/'pb_hooks/talent_users_lib.js'
        if helper.exists():
            shutil.copy2(helper, self.fixture.hooks/helper.name)
        self.url = self.fixture.url
        self.super_headers = {'Authorization': self.fixture.token}
        collection = self.fixture.client.request('GET','/api/collections/users')
        self.rules_before = {'listRule':'id = @request.auth.id','viewRule':'id = @request.auth.id',
                             'createRule':None,'updateRule':None,'deleteRule':'id = @request.auth.id'}
        fields = collection['schema']
        if not any(field['name']=='role' for field in fields):
            fields.append({'name':'role','type':'text','required':False,'options':{}})
        self.fixture.client.request('PATCH','/api/collections/users',{'schema':fields,**self.rules_before})
        self.admin = self.seed('admin-a@example.test','Admin A','admin')
        self.other_admin = self.seed('admin-b@example.test','Admin B','admin')
        self.reader = self.seed('reader@example.test','Reader','user')
        self.service = self.seed('service@example.test','Operational service','admin',username='service')
        self.admin_token = self.login(self.admin['email'])
        self.reader_token = self.login(self.reader['email'])
        self.service_token = self.login(self.service['email'])

    def seed(self,email,name,role,**extra):
        return self.fixture.client.request('POST','/api/collections/users/records',{
            'email':email,'name':name,'role':role,'password':PASSWORD,'passwordConfirm':PASSWORD,**extra})

    def login(self,email,password=PASSWORD):
        response = requests.post(self.url+'/api/collections/users/auth-with-password',
                                 json={'identity':email,'password':password},timeout=10)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['token']

    def call(self,method,path='',*,body=None,token=None):
        headers = {'Authorization': 'Bearer '+(self.admin_token if token is None else token)} if token!='' else {}
        return requests.request(method,self.url+'/api/talent/users'+path,json=body,headers=headers,timeout=15)

    def live(self,record):
        return self.fixture.client.request('GET','/api/collections/users/records/'+record['id'])

    def assert_safe(self,item):
        self.assertEqual(set(item),SAFE_FIELDS)
        for key in ['password','passwordHash','tokenKey','passwordConfirm']:
            self.assertNotIn(key,item)

    def role_body(self,record,role):
        current = self.live(record)
        return {'role':role,'expected_role':current['role'],'expected_updated':current['updated']}

    def remove_body(self,record):
        current = self.live(record)
        return {'expected_role':current['role'],'expected_updated':current['updated'],
                'confirm_email':current['email']}

    def test_remove_deletes_only_selected_account_and_revokes_authentication(self):
        for name,fields in [('remove_talent',[{'name':'full_name','type':'text'}]),
                            ('remove_audit',[{'name':'actor_id','type':'text'},{'name':'event','type':'text'}])]:
            self.fixture.client.request('POST','/api/collections',{'name':name,'type':'base','schema':fields})
        person=self.fixture.client.request('POST','/api/collections/remove_talent/records',{'full_name':'Synthetic talent'})
        audit=self.fixture.client.request('POST','/api/collections/remove_audit/records',{'actor_id':self.reader['id'],'event':'historical_action'})
        untouched={record['id']:self.live(record) for record in [self.admin,self.other_admin,self.service]}
        response=self.call('POST','/'+self.reader['id']+'/remove',body=self.remove_body(self.reader))
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json(),{'id':self.reader['id'],'outcome':'user_removed'})
        self.assertEqual(response.headers.get('Cache-Control'),'no-store')
        self.assertEqual(requests.get(self.url+'/api/collections/users/records/'+self.reader['id'],headers=self.super_headers,timeout=10).status_code,404)
        refresh=requests.post(self.url+'/api/collections/users/auth-refresh',headers={'Authorization':'Bearer '+self.reader_token},timeout=10)
        self.assertEqual(refresh.status_code,401)
        login=requests.post(self.url+'/api/collections/users/auth-with-password',json={'identity':self.reader['email'],'password':PASSWORD},timeout=10)
        self.assertEqual(login.status_code,400)
        for rid,before in untouched.items():
            self.assertEqual(self.fixture.client.request('GET','/api/collections/users/records/'+rid),before)
        self.assertEqual(self.fixture.client.request('GET','/api/collections/remove_talent/records/'+person['id']),person)
        self.assertEqual(self.fixture.client.request('GET','/api/collections/remove_audit/records/'+audit['id']),audit)

    def test_remove_rejects_permissions_invalid_confirmation_and_stale_baselines(self):
        path='/'+self.reader['id']+'/remove'
        body=self.remove_body(self.reader)
        for token,status in [('',401),(self.reader_token,403),(self.fixture.token,403)]:
            response=self.call('POST',path,body=body,token=token)
            self.assertEqual(response.status_code,status,response.text)
        for changes in [{'confirm_email':'wrong@example.test'},{'confirm_email':'READER@example.test'},
                        {'confirm_email':' '+self.reader['email']},{'confirm_email':None},
                        {'unexpected':'value'},{'expected_updated':''}]:
            response=self.call('POST',path,body={**body,**changes})
            self.assertEqual(response.status_code,400,response.text)
        for changes in [{'expected_updated':'stale'},{'expected_role':'admin'}]:
            response=self.call('POST',path,body={**body,**changes})
            self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(self.live(self.reader)['role'],'user')
        self.fixture.client.request('PATCH','/api/collections/users/records/'+self.admin['id'],{'role':'user'})
        self.assertEqual(self.call('POST',path,body=body).status_code,403)

    def test_remove_protects_self_services_and_last_human_admin(self):
        for record in [self.admin,self.service]:
            response=self.call('POST','/'+record['id']+'/remove',body=self.remove_body(record))
            self.assertEqual(response.status_code,403,response.text)
        reserved=self.seed('agent@example.com','Synthetic operational account','admin')
        self.assertEqual(self.call('POST','/'+reserved['id']+'/remove',body=self.remove_body(reserved)).status_code,403)
        self.fixture.client.request('PATCH','/api/collections/users/records/'+self.other_admin['id'],{'role':'user'})
        response=self.call('POST','/'+self.admin['id']+'/remove',body=self.remove_body(self.admin),token=self.service_token)
        self.assertEqual(response.status_code,403,response.text)
        self.assertEqual(response.json()['error'],'last_admin_protected')

    def test_remove_blocks_single_and_multi_reverse_references_without_cascade_or_clearing(self):
        users=self.fixture.client.request('GET','/api/collections/users')
        for suffix,max_select,cascade in [('single',1,True),('multi',10,False)]:
            collection=self.fixture.client.request('POST','/api/collections',{'name':'remove_links_'+suffix,'type':'base',
                'schema':[{'name':'actors','type':'relation','options':{'collectionId':users['id'],'cascadeDelete':cascade,'minSelect':0,'maxSelect':max_select,'displayFields':[]}}]})
            link=self.fixture.client.request('POST','/api/collections/'+collection['id']+'/records',{'actors':self.reader['id'] if max_select==1 else [self.admin['id'],self.reader['id']]})
            response=self.call('POST','/'+self.reader['id']+'/remove',body=self.remove_body(self.reader))
            self.assertEqual(response.status_code,409,response.text)
            self.assertEqual(response.json()['error'],'user_referenced')
            self.assertEqual(self.fixture.client.request('GET','/api/collections/'+collection['id']+'/records/'+link['id']),link)
            self.assertEqual(self.live(self.reader)['id'],self.reader['id'])
            cleanup=requests.delete(self.url+'/api/collections/'+collection['id']+'/records/'+link['id'],headers=self.super_headers,timeout=10)
            self.assertEqual(cleanup.status_code,204,cleanup.text)

    def test_remove_allows_unrelated_user_relations_in_base_and_auth_collections(self):
        users=self.fixture.client.request('GET','/api/collections/users')
        links=[]
        for kind in ['base','auth']:
            collection=self.fixture.client.request('POST','/api/collections',{'name':'remove_other_'+kind,'type':kind,
                'schema':[{'name':'reviewers','type':'relation','options':{'collectionId':users['id'],'cascadeDelete':True,'minSelect':0,'maxSelect':5,'displayFields':[]}}]})
            payload={'reviewers':[self.other_admin['id']]}
            if kind=='auth':payload.update(email='linked-auth@example.test',password=PASSWORD,passwordConfirm=PASSWORD)
            link=self.fixture.client.request('POST','/api/collections/'+collection['id']+'/records',payload)
            links.append((collection,link))
        response=self.call('POST','/'+self.reader['id']+'/remove',body=self.remove_body(self.reader))
        self.assertEqual(response.status_code,200,response.text)
        for collection,link in links:
            self.assertEqual(self.fixture.client.request('GET','/api/collections/'+collection['id']+'/records/'+link['id']),link)

    def test_remove_blocks_auth_collection_reverse_reference(self):
        users=self.fixture.client.request('GET','/api/collections/users')
        collection=self.fixture.client.request('POST','/api/collections',{'name':'remove_auth_linked','type':'auth',
            'schema':[{'name':'reviewer','type':'relation','options':{'collectionId':users['id'],'cascadeDelete':False,'minSelect':0,'maxSelect':1,'displayFields':[]}}]})
        link=self.fixture.client.request('POST','/api/collections/'+collection['id']+'/records',
            {'email':'linked-auth@example.test','password':PASSWORD,'passwordConfirm':PASSWORD,'reviewer':self.reader['id']})
        response=self.call('POST','/'+self.reader['id']+'/remove',body=self.remove_body(self.reader))
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(response.json()['error'],'user_referenced')
        self.assertEqual(self.fixture.client.request('GET','/api/collections/'+collection['id']+'/records/'+link['id']),link)

    def test_concurrent_remove_and_demotion_preserve_human_admin_and_fresh_actor(self):
        other_token=self.login(self.other_admin['email'])
        remove=self.remove_body(self.other_admin)
        demote=self.role_body(self.admin,'user')
        def run(index):
            return (self.call('POST','/'+self.other_admin['id']+'/remove',body=remove)
                    if index==0 else self.call('POST','/'+self.admin['id']+'/role',body=demote,token=other_token)).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes=list(pool.map(run,[0,1]))
        self.assertEqual(codes.count(200),1,codes)
        self.assertTrue(all(code in [200,401,403] for code in codes),codes)
        admins=self.fixture.client.request('GET','/api/collections/users/records?filter='+requests.utils.quote('role="admin"'))['items']
        self.assertEqual(sum(user['username']!='service' for user in admins),1)

    def test_list_is_admin_only_paginated_safe_and_uncached(self):
        for token,status in [('',401),(self.reader_token,403),(self.fixture.token,403)]:
            response = self.call('GET',token=token)
            self.assertEqual(response.status_code,status,response.text)
            self.assertEqual(response.headers.get('Cache-Control'),'no-store')
        response = self.call('GET','?page=1&perPage=2')
        self.assertEqual(response.status_code,200,response.text)
        data = response.json()
        self.assertEqual((data['page'],data['perPage'],data['totalItems'],data['totalPages']),(1,2,4,2))
        self.assertEqual(len(data['items']),2)
        self.assertEqual(response.headers.get('Cache-Control'),'no-store')
        for item in data['items']:
            self.assert_safe(item)
        data = self.call('GET').json()
        self.assertEqual(next(x for x in data['items'] if x['id']==self.admin['id'])['is_self'],True)
        self.assertEqual(next(x for x in data['items'] if x['id']==self.service['id'])['is_service'],True)
        self.assertEqual(self.call('GET','?page=0').status_code,400)
        self.assertEqual(self.call('GET','?perPage=9999').status_code,400)

    def test_create_validates_and_returns_only_safe_account(self):
        payload = {'name':'New Person','email':'new@example.test','role':'user',
                   'password':PASSWORD,'passwordConfirm':PASSWORD}
        response = self.call('POST',body=payload)
        self.assertEqual(response.status_code,201,response.text)
        item = response.json()['item'];self.assert_safe(item)
        self.assertEqual((item['name'],item['email'],item['role']),('New Person','new@example.test','user'))
        self.login(item['email'])
        self.assertEqual(self.call('POST',body=payload).status_code,400)
        for changes in [{'role':'superuser'},{'email':'not-email'},{'name':''},
                        {'password':'short','passwordConfirm':'short'},
                        {'passwordConfirm':'different'},{'verified':True},{'tokenKey':'spoof'}]:
            bad = {**payload,'email':'other@example.test',**changes}
            response = self.call('POST',body=bad)
            self.assertEqual(response.status_code,400,response.text)
            self.assertNotIn(PASSWORD,response.text)
        self.assertEqual(self.call('POST',body=payload,token=self.reader_token).status_code,403)
        self.assertEqual(self.call('POST',body=payload,token=self.fixture.token).status_code,403)

    def test_role_edit_uses_exact_baseline_and_protects_self_and_services(self):
        body = self.role_body(self.reader,'admin')
        response = self.call('POST','/'+self.reader['id']+'/role',body=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assert_safe(response.json()['item'])
        self.assertEqual(self.live(self.reader)['role'],'admin')
        self.assertEqual(self.call('POST','/'+self.reader['id']+'/role',body=body).status_code,409)
        for target in [self.admin,self.service]:
            response=self.call('POST','/'+target['id']+'/role',body=self.role_body(target,'user'))
            self.assertEqual(response.status_code,403,response.text)
        body=self.role_body(self.other_admin,'user')
        for changes in [{'role':'owner'},{'email':'spoof@example.test'},{'expected_updated':'stale'}]:
            response=self.call('POST','/'+self.other_admin['id']+'/role',body={**body,**changes})
            self.assertEqual(response.status_code,409 if changes.get('expected_updated') else 400,response.text)
        response=self.call('POST','/'+self.other_admin['id']+'/role',body=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.live(self.other_admin)['role'],'user')

    def test_demoted_actor_old_token_cannot_manage_users(self):
        self.fixture.client.request('PATCH','/api/collections/users/records/'+self.admin['id'],{'role':'user'})
        self.assertEqual(self.call('GET').status_code,403)
        self.assertEqual(self.call('POST','/'+self.reader['id']+'/role',body=self.role_body(self.reader,'admin')).status_code,403)
        body={'password':NEW_PASSWORD,'passwordConfirm':NEW_PASSWORD,'expected_updated':self.live(self.reader)['updated']}
        self.assertEqual(self.call('POST','/'+self.reader['id']+'/password',body=body).status_code,403)

    def test_last_human_admin_cannot_be_demoted_by_service(self):
        self.fixture.client.request('PATCH','/api/collections/users/records/'+self.other_admin['id'],{'role':'user'})
        response=self.call('POST','/'+self.admin['id']+'/role',body=self.role_body(self.admin,'user'),token=self.service_token)
        self.assertEqual(response.status_code,403,response.text)
        self.assertEqual(self.live(self.admin)['role'],'admin')

    def test_concurrent_admin_demotions_leave_one_human_admin(self):
        other_token=self.login(self.other_admin['email'])
        jobs=[(self.other_admin,self.admin_token),(self.admin,other_token)]
        bodies=[self.role_body(target,'user') for target,_ in jobs]
        def run(index):
            target,token=jobs[index]
            return self.call('POST','/'+target['id']+'/role',body=bodies[index],token=token).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes=list(pool.map(run,[0,1]))
        self.assertEqual(sorted(codes),[200,403],codes)
        self.assertEqual(sum(self.live(record)['role']=='admin' for record in [self.admin,self.other_admin]),1)

    def test_password_reset_revokes_tokens_and_preserves_role_and_email(self):
        before=self.live(self.reader)
        body={'password':NEW_PASSWORD,'passwordConfirm':NEW_PASSWORD,'expected_updated':before['updated']}
        response=self.call('POST','/'+self.reader['id']+'/password',body=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json(),{'id':self.reader['id'],'outcome':'password_updated','is_self':False})
        self.assertNotIn(NEW_PASSWORD,response.text)
        old=requests.post(self.url+'/api/collections/users/auth-refresh',headers={'Authorization':'Bearer '+self.reader_token},timeout=10)
        self.assertEqual(old.status_code,401,old.text)
        login=requests.post(self.url+'/api/collections/users/auth-with-password',json={'identity':self.reader['email'],'password':PASSWORD},timeout=10)
        self.assertEqual(login.status_code,400,login.text)
        self.login(self.reader['email'],NEW_PASSWORD)
        after=self.live(self.reader)
        for key in ['email','role','name','verified']:
            self.assertEqual(before[key],after[key])
        self.assertEqual(self.call('POST','/'+self.reader['id']+'/password',body=body).status_code,409)
        log=(self.fixture.root/'server.log').read_text(encoding='utf-8')
        self.assertNotIn(PASSWORD,log)
        self.assertNotIn(NEW_PASSWORD,log)

    def test_password_reset_validation_protection_and_self_receipt(self):
        body={'password':NEW_PASSWORD,'passwordConfirm':NEW_PASSWORD,'expected_updated':self.live(self.reader)['updated']}
        for changes in [{'passwordConfirm':'mismatch'},{'password':'short','passwordConfirm':'short'},
                        {'role':'admin'},{'expected_updated':'stale'}]:
            response=self.call('POST','/'+self.reader['id']+'/password',body={**body,**changes})
            self.assertEqual(response.status_code,409 if changes.get('expected_updated') else 400,response.text)
        body['expected_updated']=self.live(self.service)['updated']
        self.assertEqual(self.call('POST','/'+self.service['id']+'/password',body=body).status_code,403)
        body['expected_updated']=self.live(self.admin)['updated']
        response=self.call('POST','/'+self.admin['id']+'/password',body=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['is_self'])
        self.login(self.admin['email'],NEW_PASSWORD)

    def test_management_does_not_change_collection_rules(self):
        collection=self.fixture.client.request('GET','/api/collections/users')
        self.assertEqual(self.rules_before,{key:collection.get(key) for key in self.rules_before})

    def test_raw_record_routes_cannot_bypass_management_guards(self):
        for record,token in [(self.admin,self.admin_token),(self.reader,self.reader_token),
                             (self.service,self.service_token)]:
            headers={'Authorization':'Bearer '+token}
            response=requests.delete(self.url+'/api/collections/users/records/'+record['id'],headers=headers,timeout=10)
            self.assertEqual(response.status_code,403,response.text)
            response=requests.patch(self.url+'/api/collections/users/records/'+record['id'],headers=headers,
                                    json={'role':'admin'},timeout=10)
            self.assertIn(response.status_code,[403,404],response.text)
        response=requests.post(self.url+'/api/collections/users/records',headers={'Authorization':'Bearer '+self.reader_token},
            json={'email':'raw@example.test','password':PASSWORD,'passwordConfirm':PASSWORD,'role':'admin'},timeout=10)
        self.assertEqual(response.status_code,403,response.text)
        response=requests.delete(self.url+'/api/collections/users/records/'+self.reader['id'],headers=self.super_headers,timeout=10)
        self.assertEqual(response.status_code,204,response.text)

    def test_oversized_password_is_rejected_without_account_changes(self):
        before=self.live(self.reader)
        for value in ['x'*73,'é'*40]:
            body={'password':value,'passwordConfirm':value,'expected_updated':before['updated']}
            response=self.call('POST','/'+self.reader['id']+'/password',body=body)
            self.assertEqual(response.status_code,400,response.text)
            self.assertEqual(self.live(self.reader)['updated'],before['updated'])
            self.login(self.reader['email'])
            payload={'name':'Long Password','email':'too-long@example.test','role':'user',
                     'password':value,'passwordConfirm':value}
            self.assertEqual(self.call('POST',body=payload).status_code,400)

    def test_valid_bcrypt_boundary_password_is_not_truncated(self):
        value='é'*36
        body={'password':value,'passwordConfirm':value,'expected_updated':self.live(self.reader)['updated']}
        response=self.call('POST','/'+self.reader['id']+'/password',body=body)
        self.assertEqual(response.status_code,200,response.text)
        self.login(self.reader['email'],value)

    def test_reserved_service_email_is_protected_without_service_username(self):
        record=self.seed('agent@example.com','Synthetic automation','admin')
        self.assertNotEqual(record['username'],'service')
        response=self.call('POST','/'+record['id']+'/role',body=self.role_body(record,'user'))
        self.assertEqual(response.status_code,403,response.text)
        body={'password':NEW_PASSWORD,'passwordConfirm':NEW_PASSWORD,'expected_updated':self.live(record)['updated']}
        self.assertEqual(self.call('POST','/'+record['id']+'/password',body=body).status_code,403)

    def test_coexists_with_existing_hooks(self):
        self.assertEqual(requests.get(self.url+'/api/health',timeout=10).status_code,200)
        self.assertEqual(requests.post(self.url+'/api/talent/monthly-record',json={},timeout=10).status_code,401)
        self.assertEqual(self.call('GET').status_code,200)
        payload={'name':'Coexistence','email':'coexist@example.test','role':'user',
                 'password':PASSWORD,'passwordConfirm':PASSWORD}
        created=self.call('POST',body=payload)
        self.assertEqual(created.status_code,201,created.text)
        record=created.json()['item']
        old_token=self.login(record['email'])
        body={'password':NEW_PASSWORD,'passwordConfirm':NEW_PASSWORD,'expected_updated':record['updated']}
        response=self.call('POST','/'+record['id']+'/password',body=body)
        self.assertEqual(response.status_code,200,response.text)
        current_token=self.login(record['email'],NEW_PASSWORD)
        refresh=requests.post(self.url+'/api/collections/users/auth-refresh',headers={'Authorization':'Bearer '+old_token},timeout=10)
        self.assertEqual(refresh.status_code,401)
        removed=self.call('POST','/'+record['id']+'/remove',body=self.remove_body(record))
        self.assertEqual(removed.status_code,200,removed.text)
        refresh=requests.post(self.url+'/api/collections/users/auth-refresh',headers={'Authorization':'Bearer '+current_token},timeout=10)
        self.assertEqual(refresh.status_code,401)


if __name__=='__main__':
    unittest.main()
