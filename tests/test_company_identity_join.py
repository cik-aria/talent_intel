import unittest,json
from datetime import datetime,timezone,timedelta
import test_entity_apply as writer
from test_directory_adapters import HTML,URL
from talent_ingest.source_registry import path_for,fingerprint
from talent_ingest.artifacts import save_snapshot
from talent_ingest.company_discovery import CompanyDiscovery
from talent_ingest.entity_apply import EntityApplyClient

class IdentityJoinIntegration(unittest.TestCase):
 setUp=writer.EntityApplyIntegration.setUp
 def seed_before_v2(self):
  if self._testMethodName in {
   'test_subsidiary_identifier_collision_cannot_repurpose_parent',
   'test_non_subsidiary_source_can_resolve_its_context',
   'test_legacy_pending_parent_write_is_not_dispatched',
   'test_legacy_committed_parent_write_reported_with_discrepancy',
  }:
   self.pb.client.request('PATCH',path_for('organisations',self.company['id']),
                          {'registration_number':'123','registration_jurisdiction':'MY'})
 def engine(self,legal_name='EXAMPLE & PARTNERS SDN BHD',url='https://example.org'):
  self.registry.put_immutable('coverage_groups',{'id':fingerprint(['group','state_glc'])[:15],'group_key':'state_glc','label':'State GLC','selected':True})
  endpoint=self.registry.register_endpoint(company=self.company['id'],url=URL,purpose='cohort_list',discovery_scope='state_glc',adapter_version='pkns-subsidiaries:v1',allowed_facts=['name','company','group_key','status','effective_from','effective_to'])
  now=datetime.now(timezone.utc)-timedelta(seconds=1)
  def capture(endpoint,content):
   manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website=endpoint['url'],pages=[{'url':endpoint['url'],'content':content,'fetched_at':now.isoformat()}],failures=[])
   return self.registry.import_capture(endpoint['id'],manifest,now=now)
  directory=capture(endpoint,HTML)
  legal_endpoint=self.registry.register_endpoint(company=self.company['id'],url=url,purpose='company_identity',adapter_version='synthetic-legal:v1',allowed_facts=['registration_number','registration_jurisdiction'])
  content=legal_name+' | Company registration: 123 | Jurisdiction: MY'
  legal=capture(legal_endpoint,content)
  def adapter(e,s,c):
   if c!=content:raise ValueError('fixture changed')
   return {'name_raw':legal_name,'registration_number':'123','jurisdiction':'MY','quote':content,'quote_start':0,'quote_end':len(content)}
  dispatcher=EntityApplyClient(self.pb.url,self.headers['Authorization'].split(' ',1)[1],self.pb.root/'joined_dispatch')
  engine=CompanyDiscovery(self.registry,dispatcher,identity_adapters={'synthetic-legal:v1':adapter})
  row=engine.analyse(directory['id'],now=now)['rows'][0]
  return engine,directory,legal,row,now
 def test_create_company_keeps_separate_proof_per_field(self):
  engine,directory,legal,row,now=self.engine()
  ready=engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})
  self.assertEqual(ready['counts'],{'new_candidate':1})
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'applied',result)
  self.assertNotEqual(result['company'],self.company['id'])
  parent=self.registry.get('organisations',self.company['id'])
  self.assertEqual(parent['name'],self.company['name'])
  evidence=self.pb.client.records('record_evidence')
  for e in evidence:
   expected=legal['id'] if e['field_path'] in ('registration_number','registration_jurisdiction') else directory['id']
   self.assertEqual(e['source'],expected)
  again=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(again['outcome'],'already_applied');self.assertEqual(len(self.pb.client.records('organisations')),2)
  with self.assertRaises(ValueError):engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now)
 def test_wrong_legal_name_rejected(self):
  engine,directory,legal,row,now=self.engine(legal_name='OTHER COMPANY SDN BHD')
  with self.assertRaises(ValueError):engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])
 def test_unlinked_site_rejected(self):
  engine,directory,legal,row,now=self.engine(url='https://other.example')
  with self.assertRaises(ValueError):engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
 def test_unknown_adapter_and_mutated_capture_rejected(self):
  engine,directory,legal,row,now=self.engine()
  saved=engine.identity_adapters;engine.identity_adapters={}
  with self.assertRaises(ValueError):engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})
  engine.identity_adapters=saved
  self.pb.client.request('PATCH',path_for('sources',legal['id']),{'content_sha256':'0'*64})
  with self.assertRaises(ValueError):engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})

 def test_fresh_directory_reuses_registered_company_id(self):
  engine,directory,legal,row,now=self.engine()
  first=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  engine,directory,legal,row,now=self.engine()
  second=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(first['company'],second['company']);self.assertEqual(first['membership'],second['membership'])
  self.assertEqual(len(self.pb.client.records('organisations')),2)
 def test_pending_resume_keeps_enrichment_and_operation_identity(self):
  engine,directory,legal,row,now=self.engine();original=engine.dispatcher.dispatch
  def interrupted(payload):
   original(payload)
   raise RuntimeError('stopped after commit')
  engine.dispatcher.dispatch=interrupted
  with self.assertRaises(RuntimeError):engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  engine.dispatcher.dispatch=original
  with self.assertRaises(ValueError):engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now)
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'applied');self.assertEqual(len(self.pb.client.records('organisations')),2)

 def test_subsidiary_identifier_collision_cannot_repurpose_parent(self):
  engine,directory,legal,row,now=self.engine()
  before=self.pb.client.records('organisations')
  ready=engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})
  self.assertEqual(ready['counts'],{'held_identity':1})
  self.assertEqual(ready['entries'][0]['reason'],'directory_relationship_identity_conflict')
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'held_identity')
  self.assertEqual(result['reason'],'directory_relationship_identity_conflict')
  self.assertEqual(self.pb.client.records('organisations'),before)
  self.assertEqual(self.pb.client.records('coverage_memberships'),[])
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])

 def test_non_subsidiary_source_can_resolve_its_context(self):
  engine,directory,legal,row,now=self.engine()
  original=engine.adapters['pkns-subsidiaries:v1']
  def synthetic_self_listing(endpoint,source,content):
   result=original(endpoint,source,content)
   for entry in result['rows']:entry.pop('context_relationship')
   return result
  # A synthetic control for a different source contract; production PKNS retains its relationship.
  engine.adapters['pkns-subsidiaries:v1']=synthetic_self_listing
  report=engine.inspect_entries(directory['id'],now=now,enrichments={row['key']:legal['id']})
  self.assertEqual(report['counts'],{'matched':1})
  self.assertEqual(report['entries'][0]['selected_id'],self.company['id'])

 def legacy_parent_pending(self,committed):
  engine,directory,legal,row,now=self.engine()
  before=self.pb.client.records('organisations')
  original_adapter=engine.adapters['pkns-subsidiaries:v1']
  def old_adapter(endpoint,source,content):
   result=original_adapter(endpoint,source,content)
   for entry in result['rows']:entry.pop('context_relationship')
   return result
  engine.adapters['pkns-subsidiaries:v1']=old_adapter
  dispatch=engine.dispatcher.dispatch
  def interrupted(payload):
   if committed:dispatch(payload)
   raise RuntimeError('legacy interrupted run')
  engine.dispatcher.dispatch=interrupted
  with self.assertRaises(RuntimeError):engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  engine.adapters['pkns-subsidiaries:v1']=original_adapter
  def forbidden_dispatch(payload):raise AssertionError('unsafe legacy plan must never be dispatched')
  engine.dispatcher.dispatch=forbidden_dispatch
  return engine,directory,legal,row,now,before

 def test_legacy_pending_parent_write_is_not_dispatched(self):
  engine,directory,legal,row,now,before=self.legacy_parent_pending(False)
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'uncertain')
  self.assertTrue(result['automatic_retry_disabled'])
  self.assertEqual(self.pb.client.records('organisations'),before)
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])

 def test_legacy_committed_parent_write_reported_with_discrepancy(self):
  engine,directory,legal,row,now,before=self.legacy_parent_pending(True)
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'applied_with_discrepancy')
  self.assertTrue(result['recovered_from_audit'])
  self.assertTrue(result['requires_reconciliation'])
  self.assertEqual(len(self.pb.client.records('entity_apply_audit')),1)
  self.assertEqual(self.pb.client.records('coverage_memberships'),[])

 def test_legacy_parent_company_ready_cannot_add_membership(self):
  engine,directory,legal,row,now=self.engine()
  engine._save({'id':fingerprint(['discovery',directory['id'],row['key']])[:15],
   'status':'company_ready','company':self.company['id'],'membership':'','pending_payload':None,'enrichment_source':legal['id']})
  before=self.pb.client.records('organisations')
  result=engine.apply_entry(directory['id'],row['key'],actor=self.actor['id'],now=now,identity_source=legal['id'])
  self.assertEqual(result['outcome'],'held_identity')
  self.assertEqual(result['reason'],'directory_relationship_identity_conflict')
  self.assertEqual(self.pb.client.records('organisations'),before)
  self.assertEqual(self.pb.client.records('coverage_memberships'),[])
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])
