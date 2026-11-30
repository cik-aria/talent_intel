import unittest
from importlib.util import find_spec

class EntityApplyContractTests(unittest.TestCase):
 def validator(self):
  self.assertIsNotNone(find_spec('talent_ingest.entity_apply'),'v2 writer missing')
  from talent_ingest.entity_apply import validate_operation
  return validate_operation
 def test_version_and_field_allowlist(self):
  check=self.validator()
  base={'version':'entity-apply:v1','operation':'update_person','target':'person000000001','expected_revision':0,'fields':{'full_name':'Jane Tan'}}
  check(base)
  for change in [{'version':'old'},{'fields':{'roles':[]}},{'fields':{'photo_url':'x'}},{'expected_revision':True},{'target':''}]:
   with self.subTest(change=change),self.assertRaises(ValueError):check({**base,**change})
 def test_creation_and_explicit_departure(self):
  check=self.validator()
  with self.assertRaises(ValueError):check({'version':'entity-apply:v1','operation':'create_company','target':'','expected_revision':0,'fields':{'name':'Example'}})
  with self.assertRaises(ValueError):check({'version':'entity-apply:v1','operation':'end_history','target':'history00000001','expected_revision':0,'fields':{'appointment_status':'current','end_year':2026,'end_precision':'year'}})
 def test_update_history_requires_target_and_rejects_episode_boundary_fields(self):
  check=self.validator()
  base={'version':'entity-apply:v1','operation':'update_history','target':'history00000001','expected_revision':3,
   'fields':{'role_title':'Chairman','role_title_raw':'Chairman','start_year':2026,'start_month':1,'start_day':5,'start_precision':'day'}}
  check(base)
  with self.assertRaises(ValueError):check({**base,'target':'','expected_revision':0})
  for protected in ('appointment_status','person','company','end_year'):
   with self.assertRaises(ValueError):check({**base,'fields':{**base['fields'],protected:'x'}})
 def test_confirm_appointment_only_transitions_to_current(self):
  check=self.validator()
  base={'version':'entity-apply:v1','operation':'confirm_appointment','target':'history00000001','expected_revision':1,
   'fields':{'appointment_status':'current'}}
  check(base)
  with self.assertRaises(ValueError):check({**base,'fields':{'appointment_status':'ended'}})
  with self.assertRaises(ValueError):check({**base,'target':'','expected_revision':0})
  for extra in ('role_title','start_year','end_year'):
   with self.assertRaises(ValueError):check({**base,'fields':{**base['fields'],extra:'x'}})

class EntityWriteStateBootstrap(unittest.TestCase):
 def test_missing_state_after_schema_denies_rest_until_explicit_legacy_mode(self):
  from talent_ingest.entity_apply import ROOT
  pb=Fixture(hooks=ROOT/'pb_hooks/talent_entity_apply.pb.js');self.addCleanup(pb.close)
  people,_orgs=pb.seed([{'name':'full_name','type':'text'}],[{'full_name':'Synthetic Person'}])
  migrate(pb.client,dry_run=False)
  url=pb.url+path_for('people',people[0]['id'])
  headers={'Authorization':'Bearer '+pb.token}
  missing=requests.patch(url,headers=headers,json={'full_name':'No state bypass'},timeout=5)
  self.assertIn(missing.status_code,(400,403),missing.text)
  self.assertEqual(pb.client.request('GET',path_for('people',people[0]['id']))['full_name'],'Synthetic Person')
  evidence=requests.post(pb.url+path_for('coverage_groups'),headers=headers,json={'group_key':'synthetic','label':'Synthetic','selected':True},timeout=5)
  self.assertIn(evidence.status_code,(400,403),evidence.text)
  self.assertEqual(pb.client.records('coverage_groups'),[])
  import shutil
  shutil.copy2(ROOT/'pb_hooks/talent_role_apply.pb.js',pb.hooks/'talent_role_apply.pb.js')
  pb.close();pb.start()
  url=pb.url+path_for('people',people[0]['id'])
  headers={'Authorization':'Bearer '+pb.token}
  legacy_route=requests.post(pb.url+'/api/talent/apply-role-decision',
                             headers={'Authorization':'Bearer '+pb.token},json={},timeout=5)
  self.assertEqual(legacy_route.status_code,409,legacy_route.text)
  pb.client.request('POST',path_for('entity_write_state'),
                    {'id':'v2state00000001','mode':'legacy','generation':0})
  legacy=requests.patch(url,headers=headers,json={'full_name':'Explicit legacy fixture'},timeout=5)
  self.assertEqual(legacy.status_code,200,legacy.text)

 def test_pre_schema_legacy_role_route_remains_available(self):
  import shutil
  from scripts.migrate_role_apply_schema import APPLY_AUDIT_SCHEMA
  from talent_ingest.entity_apply import ROOT
  pb=Fixture(hooks=ROOT/'pb_hooks/talent_entity_apply.pb.js');self.addCleanup(pb.close)
  people,orgs=pb.seed([{'name':'full_name','type':'text'},
                        {'name':'roles','type':'json','options':{'maxSize':1000000}},
                        {'name':'revision','type':'number'}],
                       [{'full_name':'Synthetic Person','roles':[],'revision':0}])
  pb.client.request('POST','/api/collections',APPLY_AUDIT_SCHEMA)
  users=pb.client.request('GET','/api/collections/users')
  pb.client.request('PATCH','/api/collections/users',
                    {'schema':[*users['schema'],{'name':'role','type':'text'}]})
  email='pre-schema@example.org';password='Fixture-Reviewer-123'
  pb.client.request('POST',path_for('users'),
                    {'email':email,'password':password,'passwordConfirm':password,'role':'admin'})
  shutil.copy2(ROOT/'pb_hooks/talent_role_apply.pb.js',pb.hooks/'talent_role_apply.pb.js')
  pb.close();pb.start()
  login=requests.post(pb.url+'/api/collections/users/auth-with-password',
                      json={'identity':email,'password':password},timeout=5)
  self.assertEqual(login.status_code,200,login.text)
  payload={'person_id':people[0]['id'],'org_id':orgs[0]['org_id'],
           'expected_revision':0,'expected_roles':[],
           'idempotency_key':uuid4().hex,'operation':'add_role','before':None,
           'after':{'org_id':orgs[0]['org_id'],'role_title':'Legacy Director'},
           'evidence_urls':['https://example.org/board'],'role_decision_ref':'fixture#legacy'}
  response=requests.post(pb.url+'/api/talent/apply-role-decision',
                         headers={'Authorization':'Bearer '+login.json()['token']},json=payload,timeout=5)
  self.assertEqual(response.status_code,200,response.text)
  self.assertEqual(response.json()['outcome'],'applied')
  self.assertEqual(pb.client.request('GET',path_for('people',people[0]['id']))['revision'],1)

 def test_legacy_role_route_remains_available_under_explicit_legacy_state(self):
  import shutil
  from scripts.migrate_role_apply_schema import APPLY_AUDIT_SCHEMA
  from talent_ingest.entity_apply import ROOT
  pb=Fixture(hooks=ROOT/'pb_hooks/talent_entity_apply.pb.js');self.addCleanup(pb.close)
  people,orgs=pb.seed([{'name':'full_name','type':'text'},
                        {'name':'roles','type':'json','options':{'maxSize':1000000}}],
                       [{'full_name':'Synthetic Person','roles':[]}])
  migrate(pb.client,dry_run=False)
  pb.client.request('POST',path_for('entity_write_state'),
                    {'id':'v2state00000001','mode':'legacy','generation':0})
  pb.client.request('POST','/api/collections',APPLY_AUDIT_SCHEMA)
  users=pb.client.request('GET','/api/collections/users')
  pb.client.request('PATCH','/api/collections/users',
                    {'schema':[*users['schema'],{'name':'role','type':'text'}]})
  email='reviewer@example.org';password='Fixture-Reviewer-123'
  pb.client.request('POST',path_for('users'),
                    {'email':email,'password':password,'passwordConfirm':password,'role':'admin'})
  shutil.copy2(ROOT/'pb_hooks/talent_role_apply.pb.js',pb.hooks/'talent_role_apply.pb.js')
  pb.close();pb.start()
  login=requests.post(pb.url+'/api/collections/users/auth-with-password',
                      json={'identity':email,'password':password},timeout=5)
  self.assertEqual(login.status_code,200,login.text)
  payload={'person_id':people[0]['id'],'org_id':orgs[0]['org_id'],
           'expected_revision':0,'expected_roles':[],
           'idempotency_key':uuid4().hex,'operation':'add_role','before':None,
           'after':{'org_id':orgs[0]['org_id'],'role_title':'Legacy Director'},
           'evidence_urls':['https://example.org/board'],'role_decision_ref':'fixture#legacy'}
  response=requests.post(pb.url+'/api/talent/apply-role-decision',
                         headers={'Authorization':'Bearer '+login.json()['token']},json=payload,timeout=5)
  self.assertEqual(response.status_code,200,response.text)
  self.assertEqual(response.json()['outcome'],'applied')
  current=pb.client.request('GET',path_for('people',people[0]['id']))
  self.assertEqual(current['revision'],1)
  self.assertEqual(len(current['roles']),1)

if __name__=='__main__':unittest.main()

# Real-PocketBase transaction tests; fixture instances contain synthetic records only.
from datetime import datetime,timezone,timedelta
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import requests
from pathlib import Path
from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry,path_for
from talent_ingest.artifacts import save_snapshot

class EntityApplyIntegration(unittest.TestCase):
 def setUp(self):
  from talent_ingest.entity_apply import ROOT
  self.pb=Fixture(hooks=ROOT/'pb_hooks/talent_entity_apply.pb.js');self.addCleanup(self.pb.close)
  people,orgs=self.pb.seed([{'name':'full_name','type':'text'},{'name':'score','type':'number'},{'name':'roles','type':'json','options':{'maxSize':1000000}}],[{'full_name':'Jane Tan','roles':[],'score':1e-7}])
  migrate(self.pb.client,dry_run=False);self.person=people[0];self.company=orgs[0]
  initial_mode='legacy' if hasattr(self,'seed_before_v2') else 'v2_rehearsal'
  self.pb.client.request('POST',path_for('entity_write_state'),{'id':'v2state00000001','mode':initial_mode,'generation':0})
  self.pb.client.request('POST','/api/collections',{'name':'pipeline_services','type':'auth','schema':[{'name':'enabled','type':'bool'}],
   'options':{'allowEmailAuth':True,'allowUsernameAuth':False,'minPasswordLength':8},'listRule':None,'viewRule':None,'createRule':None,'updateRule':None,'deleteRule':None})
  self.actor=self.pb.client.request('POST',path_for('pipeline_services'),{'email':'service@example.org','password':'Fixture-Service-123','passwordConfirm':'Fixture-Service-123','enabled':True})
  r=requests.post(self.pb.url+'/api/collections/pipeline_services/auth-with-password',json={'identity':'service@example.org','password':'Fixture-Service-123'},timeout=5);r.raise_for_status();self.headers={'Authorization':'Bearer '+r.json()['token']}
  self.registry=SourceRegistry(self.pb.client,self.pb.root/'captures')
  self.endpoint=self.registry.register_endpoint(company=self.company['id'],url='https://example.org/board',purpose='board',allowed_facts=['full_name','role_title','person','company','appointment_status'],adapter_version='synthetic-apply:v1')
  self.now=datetime.now(timezone.utc)-timedelta(seconds=1);self.text='Synthetic company: Jane Tan Updated, Chairperson. NewCo Limited, MY registration 123. John New, profile https://example.org/john.'
  manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website='https://example.org',pages=[{'url':self.endpoint['url'],'content':self.text,'fetched_at':self.now.isoformat()}],failures=[])
  self.source=self.registry.import_capture(self.endpoint['id'],manifest,now=self.now)
  if hasattr(self,'seed_before_v2'):
   self.seed_before_v2()
   self.pb.client.request('PATCH',path_for('entity_write_state','v2state00000001'),{'mode':'v2_rehearsal'})
 def plan(self,operation=None,identity=None):
  from talent_ingest.entity_apply import stage_operation
  operation=operation or {'version':'entity-apply:v1','operation':'update_person','target':self.person['id'],'expected_revision':0,'fields':{'full_name':'Jane Tan Updated'}}
  proof={'source':self.source['id'],'quote':self.text,'quote_start':0,'quote_end':len(self.text)}
  plan=stage_operation(self.registry,operation,{k:proof for k in ([operation['fields']['field']] if operation['operation']=='renew_fact' else operation['fields'])},actor=self.actor['id'],operation_key=uuid4().hex,now=self.now,
    certifiers={'synthetic-apply:v1':lambda e,s,c,o,p:c==self.text and o==operation},identity=identity)
  import json
  return {'plan_id':plan['id'],'payload_hash':plan['payload_hash'],'operation_key':json.loads(plan['payload_json'])['operation_key']}
 def apply(self,payload,headers=None):
  return requests.post(self.pb.url+'/api/talent/v2/apply',headers=headers or self.headers,json=payload,timeout=15)
 def test_frozen_and_production_modes_close_legacy_rest(self):
  record_url=self.pb.url+path_for('people',self.person['id'])
  state_url=self.pb.url+path_for('entity_write_state','v2state00000001')
  admin={'Authorization':'Bearer '+self.pb.token}
  pending=self.plan()
  for mode in ('frozen','relational_v2'):
   with self.subTest(mode=mode):
    update=requests.patch(state_url,headers=admin,json={'mode':mode},timeout=5)
    self.assertEqual(update.status_code,200,update.text)
    legacy=requests.patch(record_url,headers=admin,json={'full_name':'Bypassed '+mode},timeout=5)
    self.assertIn(legacy.status_code,(400,403),legacy.text)
    self.assertEqual(self.registry.get('people',self.person['id'])['full_name'],'Jane Tan')
  self.assertEqual(self.apply(pending).json().get('outcome'),'held_conflict')
  deleted=requests.delete(state_url,headers=admin,timeout=5)
  self.assertIn(deleted.status_code,(400,403),deleted.text)
  self.assertEqual(self.registry.get('people',self.person['id'])['full_name'],'Jane Tan')

 def test_frozen_and_production_modes_close_direct_source_writes(self):
  state_path=path_for('entity_write_state','v2state00000001')
  admin={'Authorization':'Bearer '+self.pb.token}
  for mode in ('frozen','relational_v2'):
   self.pb.client.request('PATCH',state_path,{'mode':mode})
   for collection,record_id,field,value in (('source_registry',self.endpoint['id'],'usability','unsuitable'),('sources',self.source['id'],'capture_status','failed')):
    with self.subTest(mode=mode,collection=collection):
     path=path_for(collection,record_id)
     original=self.registry.get(collection,record_id)[field]
     response=requests.patch(self.pb.url+path,headers=admin,json={field:value},timeout=5)
     self.assertIn(response.status_code,(400,403),response.text)
     self.assertEqual(self.registry.get(collection,record_id)[field],original)
     self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],0)
   with self.subTest(mode=mode,operation='create_coverage_group'):
    created=requests.post(self.pb.url+path_for('coverage_groups'),headers=admin,json={'group_key':'unsafe','label':'Unsafe','selected':True},timeout=5)
    self.assertIn(created.status_code,(400,403),created.text)
    self.assertEqual(self.pb.client.records('coverage_groups'),[])
   with self.subTest(mode=mode,operation='delete_source'):
    deleted=requests.delete(self.pb.url+path_for('sources',self.source['id']),headers=admin,timeout=5)
    self.assertIn(deleted.status_code,(400,403),deleted.text)
    self.assertEqual(self.registry.get('sources',self.source['id'])['id'],self.source['id'])
   self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],0)

 def test_source_usability_transaction_retry_and_freeze(self):
  endpoint_path=path_for('source_registry',self.endpoint['id'])
  state_path=path_for('entity_write_state','v2state00000001')
  url=self.pb.url+'/api/talent/v2/source-usability'
  sealed_before_repair=self.plan()
  payload={'version':'source-usability:v1','operation_key':uuid4().hex,
           'registry_id':self.endpoint['id'],'expected_revision':0,
           'expected_usability':'pending_verification','usability':'needs_repair',
           'reason':'Synthetic source page failed independent review'}
  promotion=requests.post(url,headers=self.headers,json={**payload,'usability':'usable'},timeout=5)
  self.assertEqual(promotion.status_code,400,promotion.text)
  self.assertEqual(self.registry.get('source_registry',self.endpoint['id'])['usability'],'pending_verification')
  unauthorized=requests.post(url,headers={'Authorization':'Bearer '+self.pb.token},json=payload,timeout=5)
  self.assertIn(unauthorized.status_code,(401,403),unauthorized.text)
  self.assertEqual(self.registry.get('source_registry',self.endpoint['id'])['usability'],'pending_verification')
  first=requests.post(url,headers=self.headers,json=payload,timeout=5)
  self.assertEqual(first.status_code,200,first.text)
  self.assertEqual(first.json()['outcome'],'applied')
  changed=self.registry.get('source_registry',self.endpoint['id'])
  self.assertEqual((changed['usability'],changed['revision']),('needs_repair',1))
  state=self.pb.client.request('GET',state_path)
  self.assertEqual((state['read_epoch'],state['generation']),(1,1))
  held=self.apply(sealed_before_repair)
  self.assertEqual(held.status_code,409,held.text)
  self.assertEqual(self.registry.get('people',self.person['id'])['full_name'],'Jane Tan')
  replay=requests.post(url,headers=self.headers,json=payload,timeout=5)
  self.assertEqual(replay.status_code,200,replay.text)
  self.assertEqual(replay.json()['outcome'],'already_applied')
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
  self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],1)
  conflict=requests.post(url,headers=self.headers,json={**payload,'reason':'Different reason'},timeout=5)
  self.assertEqual(conflict.status_code,409,conflict.text)
  stale=requests.post(url,headers=self.headers,json={**payload,'operation_key':uuid4().hex},timeout=5)
  self.assertEqual(stale.status_code,409,stale.text)
  self.pb.client.request('PATCH',state_path,{'mode':'frozen'})
  frozen=requests.post(url,headers=self.headers,json={**payload,'operation_key':uuid4().hex,'expected_revision':1,'expected_usability':'needs_repair','usability':'unsuitable'},timeout=5)
  self.assertEqual(frozen.status_code,403,frozen.text)
  self.assertEqual(self.registry.get('source_registry',self.endpoint['id'])['usability'],'needs_repair')
  self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],1)

 def test_source_usability_late_audit_failure_rolls_back(self):
  state_path=path_for('entity_write_state','v2state00000001')
  operation_key=uuid4().hex
  payload={'version':'source-usability:v1','operation_key':operation_key,
           'registry_id':self.endpoint['id'],'expected_revision':0,
           'expected_usability':'pending_verification','usability':'needs_repair','reason':'Synthetic failure'}
  self.pb.client.request('POST',path_for('entity_apply_audit'),
                         {'id':'auditblocker001','operation_key':'source-usability:'+operation_key})
  response=requests.post(self.pb.url+'/api/talent/v2/source-usability',headers=self.headers,json=payload,timeout=5)
  self.assertEqual(response.status_code,409,response.text)
  current=self.registry.get('source_registry',self.endpoint['id'])
  self.assertEqual((current['usability'],current['revision']),('pending_verification',0))
  self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],0)
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)

 def test_concurrent_source_repair_has_one_commit_and_epoch(self):
  state_path=path_for('entity_write_state','v2state00000001')
  base={'version':'source-usability:v1','registry_id':self.endpoint['id'],
        'expected_revision':0,'expected_usability':'pending_verification',
        'usability':'needs_repair','reason':'Synthetic concurrent repair'}
  payloads=[{**base,'operation_key':uuid4().hex} for _ in range(2)]
  url=self.pb.url+'/api/talent/v2/source-usability'
  with ThreadPoolExecutor(max_workers=2) as pool:
   responses=list(pool.map(lambda body:requests.post(url,headers=self.headers,json=body,timeout=10),payloads))
  self.assertEqual(sorted(r.status_code for r in responses),[200,409])
  self.assertEqual(self.registry.get('source_registry',self.endpoint['id'])['revision'],1)
  state=self.pb.client.request('GET',state_path)
  self.assertEqual((state['read_epoch'],state['generation']),(1,1))
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
  winner=payloads[[r.status_code for r in responses].index(200)]
  retry=requests.post(url,headers=self.headers,json=winner,timeout=5)
  self.assertEqual(retry.status_code,200,retry.text)
  self.assertEqual(retry.json()['outcome'],'already_applied')
  self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],1)

 def test_activated_writer_cannot_return_to_legacy_after_freeze(self):
  state_url=self.pb.url+path_for('entity_write_state','v2state00000001')
  admin={'Authorization':'Bearer '+self.pb.token}
  frozen=requests.patch(state_url,headers=admin,json={'mode':'frozen'},timeout=5)
  self.assertEqual(frozen.status_code,200,frozen.text)
  rollback=requests.patch(state_url,headers=admin,json={'mode':'legacy'},timeout=5)
  self.assertIn(rollback.status_code,(400,403),rollback.text)
  state=self.pb.client.request('GET',path_for('entity_write_state','v2state00000001'))
  self.assertEqual(state['mode'],'frozen')
  self.assertTrue(state['v2_activated'])
  direct=requests.patch(self.pb.url+path_for('people',self.person['id']),
                        headers=admin,json={'full_name':'Unsafe'},timeout=5)
  self.assertIn(direct.status_code,(400,403),direct.text)

 def test_freeze_and_resume_invalidate_pre_freeze_plan(self):
  payload=self.plan()
  state_path=path_for('entity_write_state','v2state00000001')
  for mode in ('frozen','v2_rehearsal'):
   self.pb.client.request('PATCH',state_path,{'mode':mode})
  state=self.pb.client.request('GET',state_path)
  self.assertEqual(state['generation'],2)
  # A REST client cannot roll the epoch back or forward by editing generation.
  changed=self.pb.client.request('PATCH',state_path,{'generation':0})
  self.assertEqual(changed['generation'],2)
  replay=self.apply(payload)
  self.assertEqual(replay.status_code,409,replay.text)
  self.assertEqual(self.registry.get('people',self.person['id'])['full_name'],'Jane Tan')
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])

 def test_read_epoch_advances_only_for_committed_apply(self):
  state_path=path_for('entity_write_state','v2state00000001')
  def epoch():return self.pb.client.request('GET',state_path).get('read_epoch',0)
  self.assertEqual(epoch(),0)
  payload=self.plan()
  self.assertEqual(self.apply({**payload,'payload_hash':'0'*64}).status_code,409)
  self.assertEqual(epoch(),0)
  first=self.apply(payload)
  self.assertEqual(first.status_code,200,first.text)
  self.assertEqual(epoch(),1)
  retry=self.apply(payload)
  self.assertEqual(retry.status_code,200,retry.text)
  self.assertEqual(retry.json()['outcome'],'already_applied')
  self.assertEqual(epoch(),1)
  changed=self.pb.client.request('PATCH',state_path,{'read_epoch':0})
  self.assertEqual(changed['read_epoch'],1)

 def test_audit_collision_rolls_back_record_and_read_epoch(self):
  payload=self.plan()
  # The unique operation-key index fails only at the final audit save.
  self.pb.client.request('POST',path_for('entity_apply_audit'),
   {'id':'auditblocker001','operation_key':payload['operation_key']})
  before=self.registry.get('people',self.person['id'])
  response=self.apply(payload)
  self.assertEqual(response.status_code,409,response.text)
  self.assertEqual(self.registry.get('people',self.person['id']),before)
  state=self.pb.client.request('GET',path_for('entity_write_state','v2state00000001'))
  self.assertEqual(state['read_epoch'],0)
  self.assertEqual(state['generation'],0)
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
  self.assertEqual(self.pb.client.records('record_evidence'),[])

 def test_atomic_update_retry_audit_and_forged_rest(self):
  payload=self.plan();r=self.apply(payload);self.assertEqual(r.status_code,200,r.text)
  self.assertEqual(r.json()['outcome'],'applied')
  again=self.apply(payload);self.assertEqual(again.status_code,200,again.text);self.assertEqual(again.json()['outcome'],'already_applied')
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
  import json
  audit=self.pb.client.records('entity_apply_audit')[0]
  self.assertEqual(json.loads(audit['before_json'])['target']['full_name'],'Jane Tan')
  self.assertEqual(json.loads(audit['after_json'])['target']['full_name'],'Jane Tan Updated')
  self.assertEqual(len(self.pb.client.records('record_evidence')),1)
  self.assertEqual(len(self.pb.client.records('fact_verifications')),1)
  self.assertEqual(self.registry.get('people',self.person['id'])['revision'],1)
  url=self.pb.url+path_for('people',self.person['id'])
  for headers in [self.headers,{'Authorization':'Bearer '+self.pb.token}]:
   self.assertIn(requests.patch(url,headers=headers,json={'full_name':'Forged'},timeout=5).status_code,(400,403,404))
  self.assertEqual(self.apply({**payload,'payload_hash':'0'*64}).status_code,409)
  self.assertEqual(self.apply(payload,{'Authorization':'Bearer '+self.pb.token}).status_code,401)
 def test_concurrent_stale_updates_commit_once(self):
  plans=[self.plan() for _ in range(6)]
  with ThreadPoolExecutor(max_workers=6) as pool:responses=list(pool.map(self.apply,plans))
  self.assertEqual(sum(r.status_code==200 for r in responses),1,[r.text for r in responses])
  self.assertTrue(all(r.status_code in (200,409) for r in responses))
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
 def test_source_mutation_rejects_without_partial_write(self):
  payload=self.plan()
  self.pb.client.request('PATCH',path_for('sources',self.source['id']),{'content_sha256':'0'*64})
  self.assertEqual(self.apply(payload).status_code,409)
  self.assertEqual(self.registry.get('people',self.person['id'])['full_name'],'Jane Tan')
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])
 def test_history_projection_commits_with_evidence(self):
  op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,
   'fields':{'person':self.person['id'],'company':self.company['id'],'role_title':'Chairperson','appointment_status':'current'}}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  person=self.registry.get('people',self.person['id']);self.assertEqual(len(person['roles']),1)
  self.assertEqual(person['roles'][0]['history_id'],r.json()['target_id'])
  self.assertEqual(len(self.pb.client.records('record_evidence')),4)

 def test_lost_response_recovers_committed_audit(self):
  from talent_ingest.entity_apply import EntityApplyClient
  payload=self.plan();token=self.headers['Authorization'].split(' ',1)[1]
  client=EntityApplyClient(self.pb.url,token,self.pb.root/'dispatch')
  original=client.session.post
  def lost(*args,**kwargs):
   response=original(*args,**kwargs)
   self.assertEqual(response.status_code,200,response.text)
   raise requests.Timeout('simulated response lost after commit')
  client.session.post=lost
  result=client.dispatch(payload)
  self.assertEqual(result['outcome'],'applied');self.assertTrue(result['recovered_from_audit'])
  self.assertTrue((self.pb.root/'dispatch'/(payload['operation_key']+'.json')).exists())
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
 def mark_manual_with_named_admin(self,collection,target,field,value):
  users=self.pb.client.request('GET','/api/collections/users')
  if not any(f.get('name')=='role' for f in users['schema']):
   self.pb.client.request('PATCH','/api/collections/users',{'schema':[*users['schema'],{'name':'role','type':'text'}]})
  email='manual-'+uuid4().hex[:8]+'@example.org';password='Fixture-Manual-123'
  self.pb.client.request('POST',path_for('users'),{'email':email,'password':password,'passwordConfirm':password,'role':'admin'})
  login=requests.post(self.pb.url+'/api/collections/users/auth-with-password',
                      json={'identity':email,'password':password},timeout=5)
  self.assertEqual(login.status_code,200,login.text)
  before=self.registry.get(collection,target)
  body={'version':'manual-edit:v1','operation_key':uuid4().hex,'collection':collection,
        'target':target,'expected_revision':before['revision'],'fields':{field:value},
        'reason':'Synthetic reviewed correction for fixture'}
  response=requests.post(self.pb.url+'/api/talent/v2/manual-edit',
                         headers={'Authorization':'Bearer '+login.json()['token']},json=body,timeout=5)
  self.assertEqual(response.status_code,200,response.text)
  return response.json()

 def test_manual_target_and_legacy_writer_rejected(self):
  import shutil
  from talent_ingest.entity_apply import ROOT
  # Fixture hook loading occurs at process start; install legacy route and restart.
  shutil.copy2(ROOT/'pb_hooks/talent_role_apply.pb.js',self.pb.hooks/'talent_role_apply.pb.js')
  self.pb.close();self.pb.start();self.registry.client=self.pb.client
  payload=self.plan()
  self.mark_manual_with_named_admin('people',self.person['id'],'full_name','Jane Tan Manual')
  self.assertEqual(self.apply(payload).status_code,409)
  response=requests.post(self.pb.url+'/api/talent/apply-role-decision',headers=self.headers,json={},timeout=5)
  self.assertEqual(response.status_code,409,response.text)
  self.assertIn('legacy_writer_disabled',response.text)

 def test_legacy_role_route_cannot_write_when_frozen_or_production(self):
  import shutil
  from scripts.migrate_role_apply_schema import APPLY_AUDIT_SCHEMA
  from talent_ingest.entity_apply import ROOT
  self.pb.client.request('POST','/api/collections',APPLY_AUDIT_SCHEMA)
  users=self.pb.client.request('GET','/api/collections/users')
  self.pb.client.request('PATCH','/api/collections/users',
                         {'schema':[*users['schema'],{'name':'role','type':'text'}]})
  email='legacy-reviewer@example.org';password='Fixture-Legacy-123'
  self.pb.client.request('POST',path_for('users'),
                         {'email':email,'password':password,'passwordConfirm':password,'role':'admin'})
  login=requests.post(self.pb.url+'/api/collections/users/auth-with-password',
                      json={'identity':email,'password':password},timeout=5)
  self.assertEqual(login.status_code,200,login.text)
  headers={'Authorization':'Bearer '+login.json()['token']}
  shutil.copy2(ROOT/'pb_hooks/talent_role_apply.pb.js',self.pb.hooks/'talent_role_apply.pb.js')
  self.pb.close();self.pb.start();self.registry.client=self.pb.client
  person_path=path_for('people',self.person['id'])
  before=self.pb.client.request('GET',person_path)
  state_path=path_for('entity_write_state','v2state00000001')
  payload={'person_id':self.person['id'],'org_id':self.company['org_id'],
           'expected_revision':0,'expected_roles':[],
           'idempotency_key':'legacy-freeze-'+uuid4().hex,
           'operation':'add_role','before':None,
           'after':{'org_id':self.company['org_id'],'role_title':'Unsafe Director',
                    'is_current':True,'status':'current'},
           'evidence_urls':['https://example.org/board'],
           'role_decision_ref':'fixture#frozen'}
  for mode in ('frozen','relational_v2'):
   with self.subTest(mode=mode):
    self.pb.client.request('PATCH',state_path,{'mode':mode})
    result=requests.post(self.pb.url+'/api/talent/apply-role-decision',
                         headers=headers,json={**payload,'idempotency_key':uuid4().hex},timeout=5)
    self.assertEqual(result.status_code,409,result.text)
    self.assertEqual(self.pb.client.request('GET',person_path),before)
    self.assertEqual(self.pb.client.records('apply_audit'),[])
    self.assertEqual(self.pb.client.request('GET',state_path)['read_epoch'],0)

 def allow(self,fields):
  self.endpoint=self.registry.register_endpoint(company=self.company['id'],url='https://example.org/board',purpose='board',allowed_facts=fields,adapter_version='synthetic-apply:v1')
  manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website='https://example.org',pages=[{'url':self.endpoint['url'],'content':self.text,'fetched_at':self.now.isoformat()}],failures=[])
  self.source=self.registry.import_capture(self.endpoint['id'],manifest,now=self.now)
 def creation(self,person=False):
  from talent_ingest.entity_resolution import EntityResolver
  fields={'full_name':'John New'} if person else {'name':'NewCo Limited','registration_number':'123','registration_jurisdiction':'MY'}
  self.allow(list(fields))
  observation={'entity_type':'person' if person else 'company','name_raw':fields.get('name',fields.get('full_name')),
   'context_company':self.company['id'],'role_title':'','registration_number':'' if person else '123','jurisdiction':'' if person else 'MY',
   'profile_url':'https://example.org/john' if person else '',
   'evidence':[{'source':self.source['id'],'quote':self.text,'quote_start':0,'quote_end':len(self.text)}]}
  resolver=EntityResolver(self.registry,observers={'synthetic-apply:v1':lambda e,s,c,o:c==self.text and o==observation})
  decision=resolver.persist(resolver.resolve(observation,now=self.now),now=self.now)
  op={'version':'entity-apply:v1','operation':'create_person' if person else 'create_company','target':'','expected_revision':0,'fields':fields}
  return op,decision['id']
 def test_concurrent_duplicate_company_creation_and_identity_alias(self):
  op,identity=self.creation();plans=[self.plan(op,identity) for _ in range(5)]
  with ThreadPoolExecutor(max_workers=5) as pool:responses=list(pool.map(self.apply,plans))
  self.assertEqual(sum(r.status_code==200 for r in responses),1,[r.text for r in responses])
  self.assertEqual(len(self.pb.client.records('organisations')),2)
  self.assertEqual(len(self.pb.client.records('entity_aliases')),1)
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
 def test_creation_alias_change_after_seal_rejected(self):
  op,identity=self.creation();payload=self.plan(op,identity)
  self.pb.client.request('POST',path_for('entity_aliases'),{'company':self.company['id'],'alias_raw':'NewCo Limited','alias_type':'name','status':'accepted'})
  r=self.apply(payload);self.assertEqual(r.status_code,409,r.text);self.assertIn('identity_search_changed',r.text)
  self.assertEqual(len(self.pb.client.records('organisations')),1)
 def test_create_person_and_remaining_operation_families(self):
  op,identity=self.creation(person=True);r=self.apply(self.plan(op,identity));self.assertEqual(r.status_code,200,r.text)
  self.assertTrue(any(a['alias_type']=='verified_external_identifier' for a in self.pb.client.records('entity_aliases')))
  cases=[('update_company',self.company['id'],0,{'name':'Synthetic company updated'}),
   ('update_membership','',0,{'company':self.company['id'],'group_key':'P1','status':'verified'}),
   ('record_risk','',0,{'person':self.person['id'],'company':self.company['id'],'category':'governance','summary':'Synthetic test only','case_status':'alleged'})]
  for operation,target,revision,fields in cases:
   self.allow(list(fields));op={'version':'entity-apply:v1','operation':operation,'target':target,'expected_revision':revision,'fields':fields}
   r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  self.allow(['full_name']);op={'version':'entity-apply:v1','operation':'renew_fact','target':self.person['id'],'expected_revision':0,
    'fields':{'collection':'people','field':'full_name','value':'Jane Tan','fact_kind':'current'}}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
 def test_end_history_projects_canonical_dates(self):
  fields={'person':self.person['id'],'company':self.company['id'],'role_title':'Chairperson','appointment_status':'current','start_year':2020,'start_precision':'year'}
  self.allow(list(fields));op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,'fields':fields}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  fields={'appointment_status':'ended','end_year':2025,'end_precision':'year'};self.allow(list(fields))
  op={'version':'entity-apply:v1','operation':'end_history','target':r.json()['target_id'],'expected_revision':1,'fields':fields}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  role=self.registry.get('people',self.person['id'])['roles'][0]
  self.assertEqual((role['start_year'],role['end_year'],role['end_precision']),(2020,2025,'year'))
  self.assertFalse(role['is_current'])

 def test_confirm_appointment_transitions_future_to_current_and_projects(self):
  fields={'person':self.person['id'],'company':self.company['id'],'role_title':'Director','appointment_status':'future',
   'start_year':2020,'start_month':1,'start_day':1,'start_precision':'day'}
  self.allow(list(fields));op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,'fields':fields}
  created=self.apply(self.plan(op));self.assertEqual(created.status_code,200,created.text)
  history_id=created.json()['target_id']
  role=self.registry.get('people',self.person['id'])['roles'][0]
  self.assertFalse(role['is_current'])
  self.allow(['appointment_status'])
  op={'version':'entity-apply:v1','operation':'confirm_appointment','target':history_id,'expected_revision':1,
   'fields':{'appointment_status':'current'}}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  self.assertEqual(self.registry.get('person_history',history_id)['appointment_status'],'current')
  role=self.registry.get('people',self.person['id'])['roles'][0]
  self.assertTrue(role['is_current'])
  self.assertEqual((role['start_year'],role['start_month'],role['start_day']),(2020,1,1))

 def test_confirm_appointment_rejects_non_future_target(self):
  fields={'person':self.person['id'],'company':self.company['id'],'role_title':'Director','appointment_status':'current'}
  self.allow(list(fields));op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,'fields':fields}
  created=self.apply(self.plan(op));history_id=created.json()['target_id']
  self.allow(['appointment_status'])
  op={'version':'entity-apply:v1','operation':'confirm_appointment','target':history_id,'expected_revision':1,
   'fields':{'appointment_status':'current'}}
  with self.assertRaises(ValueError):self.plan(op)

 def test_numeric_fact_fingerprint_matches_freshness_reader(self):
  from talent_ingest.freshness import status
  self.allow(['score'])
  op={'version':'entity-apply:v1','operation':'renew_fact','target':self.person['id'],'expected_revision':0,
   'fields':{'collection':'people','field':'score','value':1e-7,'fact_kind':'current'}}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  target=self.registry.get('people',self.person['id'])
  self.assertEqual(status(self.pb.client.records('fact_verifications'),{'person':self.person['id']},'score',1e-7,
   now=datetime.now(timezone.utc),target_record=target),'current')
 def test_identity_registration_mismatch_is_rejected_before_seal(self):
  op,identity=self.creation();op['fields']['registration_number']='DIFFERENT'
  with self.assertRaises(ValueError):self.plan(op,identity)

 def test_seal_does_not_adopt_alias_inserted_after_baseline_check(self):
  op,identity=self.creation();original=self.pb.client.records;inserted=[False]
  def racing(table):
   rows=original(table)
   if table=='entity_aliases' and not inserted[0]:
    inserted[0]=True
    self.pb.client.request('POST',path_for('entity_aliases'),{'company':self.company['id'],'alias_raw':'NewCo Limited','alias_type':'name','status':'accepted'})
   return rows
  self.pb.client.records=racing
  payload=self.plan(op,identity)
  self.pb.client.records=original
  r=self.apply(payload);self.assertEqual(r.status_code,409,r.text);self.assertIn('identity_search_changed',r.text)

 def test_update_history_corrects_episode_and_projects_new_title(self):
  fields={'person':self.person['id'],'company':self.company['id'],'role_title':'Director',
   'role_title_raw':'Director','appointment_status':'current','start_year':2020,'start_precision':'year'}
  self.allow(list(fields));op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,'fields':fields}
  created=self.apply(self.plan(op));self.assertEqual(created.status_code,200,created.text)
  history_id=created.json()['target_id']
  correction={'role_title':'Chairman','role_title_raw':'Chairman','start_year':2019,'start_month':6,'start_day':1,'start_precision':'day'}
  self.allow(list(correction))
  op={'version':'entity-apply:v1','operation':'update_history','target':history_id,'expected_revision':1,'fields':correction}
  r=self.apply(self.plan(op));self.assertEqual(r.status_code,200,r.text)
  self.assertEqual(r.json()['revision'],2)
  role=self.registry.get('people',self.person['id'])['roles'][0]
  self.assertEqual((role['role_title'],role['start_year'],role['start_month'],role['start_day'],role['is_current']),
   ('Chairman',2019,6,1,True))
  # The episode boundary (person/company/appointment_status) is not editable through this operation.
  self.assertEqual(self.registry.get('person_history',history_id)['appointment_status'],'current')
  self.assertEqual(self.registry.get('person_history',history_id)['person'],self.person['id'])

 def test_update_history_rejects_stale_revision_and_manual_target(self):
  fields={'person':self.person['id'],'company':self.company['id'],'role_title':'Director','appointment_status':'current'}
  self.allow(list(fields));op={'version':'entity-apply:v1','operation':'create_history','target':'','expected_revision':0,'fields':fields}
  created=self.apply(self.plan(op));history_id=created.json()['target_id']
  correction={'role_title':'Chairman'};self.allow(list(correction))
  # Staging re-reads the target and refuses a stale-revision plan before any HTTP call.
  stale={'version':'entity-apply:v1','operation':'update_history','target':history_id,'expected_revision':0,'fields':correction}
  with self.assertRaises(ValueError):self.plan(stale)
  self.mark_manual_with_named_admin('person_history',history_id,'role_title','Director Manual')
  current={'version':'entity-apply:v1','operation':'update_history','target':history_id,'expected_revision':1,'fields':correction}
  with self.assertRaises(ValueError):self.plan(current)
