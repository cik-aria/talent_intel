import unittest
from datetime import datetime,timezone,timedelta
import test_entity_apply as writer
from talent_ingest.company_discovery import CompanyDiscovery,parse_directory
from talent_ingest.entity_apply import EntityApplyClient
from talent_ingest.artifacts import save_snapshot
from talent_ingest.source_registry import path_for,fingerprint

class DiscoveryIntegration(unittest.TestCase):
 setUp=writer.EntityApplyIntegration.setUp
 def engine(self,group='glc',status='verified',effective='2026-09-01T00:00:00Z',name='NewCo Limited',complete=True):
  row={'id':fingerprint(['group',group])[:15],'group_key':group,'label':group,'selected':True}
  self.registry.put_immutable('coverage_groups',row)
  endpoint=self.registry.register_endpoint(company=self.company['id'],url='https://example.org/'+group,purpose='cohort_list',
   allowed_facts=['name','registration_number','registration_jurisdiction','website','company','group_key','status','effective_from','effective_to'],
   adapter_version='synthetic-directory:v1',discovery_scope=group)
  text='| Company | Registration | Jurisdiction | Status | Effective | Website |\n|---|---|---|---|---|---|\n'+f'| {name} | 123 | MY | {status} | {effective} | https://example.org/newco |\n'
  now=datetime.now(timezone.utc)-timedelta(seconds=1)
  manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website='https://example.org',pages=[{'url':endpoint['url'],'content':text,'fetched_at':now.isoformat()}],failures=[])
  source=self.registry.import_capture(endpoint['id'],manifest,now=now)
  dispatcher=EntityApplyClient(self.pb.url,self.headers['Authorization'].split(' ',1)[1],self.pb.root/'discovery_dispatch')
  def adapter(e,s,c):
   if c!=text:raise ValueError('fixture source changed')
   return {'rows':parse_directory(c,group),'complete':complete}
  engine=CompanyDiscovery(self.registry,dispatcher,adapters={'synthetic-directory:v1':adapter})
  report=engine.analyse(source['id'],now=now)
  return engine,source,report,now
 def run_entry(self,**kwargs):
  engine,source,report,now=self.engine(**kwargs)
  result=engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)
  self.assertIn(result['outcome'],('applied','already_applied'),result)
  return result,engine,source,report,now
 def test_new_company_overlap_exits_and_reentry_preserve_id(self):
  result,engine,source,report,now=self.run_entry();company=result['company']
  self.assertTrue(self.registry.get('organisations',company)['scan_enabled'])
  self.assertEqual(engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)['outcome'],'already_applied')
  again,*_=self.run_entry(group='bursa_top100');self.assertEqual(again['company'],company)
  self.run_entry(status='ended',effective='2026-09-10T00:00:00Z')
  self.assertTrue(self.registry.get('organisations',company)['scan_enabled'])
  self.run_entry(group='bursa_top100',status='ended',effective='2026-09-10T00:00:00Z')
  self.assertFalse(self.registry.get('organisations',company)['scan_enabled'])
  again,*_=self.run_entry(effective='2026-09-15T00:00:00Z',name='NewCo Renamed');self.assertEqual(again['company'],company)
  self.assertTrue(self.registry.get('organisations',company)['scan_enabled'])
  self.assertEqual(len(self.pb.client.records('organisations')),2)
  memberships=self.pb.client.records('coverage_memberships');self.assertEqual(len(memberships),2)
  self.assertEqual(len(next(m for m in memberships if m['group_key']=='glc')['periods']),1)
 def test_partial_exit_never_disables(self):
  result,*_=self.run_entry()
  engine,source,report,now=self.engine(status='ended',effective='2026-09-10T00:00:00Z',complete=False)
  self.assertFalse(report['rows']);self.assertTrue(report['held'])
  self.assertTrue(self.registry.get('organisations',result['company'])['scan_enabled'])
 def test_resume_after_company_commit_does_not_duplicate(self):
  engine,source,report,now=self.engine();original=engine.dispatcher.dispatch;calls=[0]
  def interrupted(payload):
   result=original(payload);calls[0]+=1
   if calls[0]==1:raise RuntimeError('worker stopped after company commit')
   return result
  engine.dispatcher.dispatch=interrupted
  with self.assertRaises(RuntimeError):engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)
  engine.dispatcher.dispatch=original
  result=engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)
  self.assertEqual(result['outcome'],'applied');self.assertEqual(len(self.pb.client.records('organisations')),2)
  self.assertEqual(len(self.pb.client.records('coverage_memberships')),1)

 def test_stale_generation_can_be_replanned(self):
  engine,source,report,now=self.engine();original=engine.dispatcher.dispatch;calls=[0]
  def racing(payload):
   if calls[0]==0:
    state=self.registry.get('entity_write_state','v2state00000001')
    self.pb.client.request('PATCH',path_for('entity_write_state',state['id']),{'mode':'frozen'})
    self.pb.client.request('PATCH',path_for('entity_write_state',state['id']),{'mode':'v2_rehearsal'})
   calls[0]+=1
   return original(payload)
  engine.dispatcher.dispatch=racing
  result=engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)
  self.assertEqual(result['outcome'],'held_rejected')
  result=engine.apply_entry(source['id'],report['rows'][0]['key'],actor=self.actor['id'],now=now)
  self.assertEqual(result['outcome'],'applied',result)
  self.assertEqual(len(self.pb.client.records('organisations')),2)
 def test_future_exit_keeps_scan_enabled(self):
  result,*_=self.run_entry()
  self.run_entry(status='ended',effective='2099-10-01T00:00:00Z')
  self.assertTrue(self.registry.get('organisations',result['company'])['scan_enabled'])

 def test_announced_reentry_preserves_still_active_old_period(self):
  from talent_ingest.coverage import active
  result,*_=self.run_entry()
  self.run_entry(status='ended',effective='2099-10-01T00:00:00Z')
  self.run_entry(effective='2099-10-05T00:00:00Z')
  self.assertTrue(self.registry.get('organisations',result['company'])['scan_enabled'])
  member=self.pb.client.records('coverage_memberships')[0]
  self.assertTrue(active(member,datetime.now(timezone.utc)))
  self.assertFalse(active(member,datetime(2099,10,3,tzinfo=timezone.utc)))
  self.assertTrue(active(member,datetime(2099,10,5,tzinfo=timezone.utc)))

 def test_real_family_without_legal_identity_cannot_create_company(self):
  from test_directory_adapters import HTML,URL
  from talent_ingest.directory_adapters import certified_adapters
  self.registry.put_immutable('coverage_groups',{'id':fingerprint(['group','state_glc'])[:15],'group_key':'state_glc','label':'State GLC','selected':True})
  endpoint=self.registry.register_endpoint(company=self.company['id'],url=URL,purpose='cohort_list',discovery_scope='state_glc',adapter_version='pkns-subsidiaries:v1',allowed_facts=['company','group_key','status','effective_from','effective_to'])
  now=datetime.now(timezone.utc)-timedelta(seconds=1)
  manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website=URL,pages=[{'url':URL,'content':HTML,'fetched_at':now.isoformat()}],failures=[])
  source=self.registry.import_capture(endpoint['id'],manifest,now=now)
  engine=CompanyDiscovery(self.registry,None)
  report=engine.inspect_entries(source['id'],now=now)
  self.assertEqual(report['counts'],{'held_identity':1})
  self.assertEqual(report['entries'][0]['reason'],'verified_legal_identifier_required')
  result=engine.apply_entry(source['id'],report['entries'][0]['key'],actor=self.actor['id'],now=now)
  self.assertEqual(result['outcome'],'held_identity')
  self.assertEqual(len(self.pb.client.records('organisations')),1)
  self.assertEqual(self.pb.client.records('coverage_memberships'),[])
  self.assertEqual(self.pb.client.records('entity_apply_audit'),[])
