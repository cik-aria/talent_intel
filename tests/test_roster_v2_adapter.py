import json
import unittest
from pathlib import Path
from datetime import datetime, timezone
from talent_ingest.cimb import PAGE

ENDPOINT='https://www.cimb.com/en/who-we-are/leadership/_jcr_content/test.list'

def feed():
 return [{'value':section,'list':[{'value':group,'directors':[{'title':name,'label':role,'path':'https://www.cimb.com/en/who-we-are/leadership/'+section+'/'+group+'/'+slug+'.html'}]}]} for section,group,name,role,slug in [('board-of-directors','cimb-group','Jane Tan','Director','jane'),('senior-management-team','senior-management-team','John Lim','CEO','john')]]

class RosterExtractionTests(unittest.TestCase):
 def test_exact_cimb_raw_quotes_and_scope(self):
  from talent_ingest.adapter_registry import extract_roster
  text=json.dumps(feed()); pages=[{'url':PAGE,'content':'<div data-component="director-listing" data-service-url="'+ENDPOINT+'"></div>'},{'url':ENDPOINT,'content':text}]
  rows=extract_roster('cimb-roster-v2:v1','ORG00417',ENDPOINT,text,pages)
  self.assertEqual(2,len(rows))
  for row in rows:self.assertEqual(text[row['quote_start']:row['quote_end']],row['quote'])
  with self.assertRaises(ValueError):extract_roster('cimb-roster-v2:v1','ORG00000',ENDPOINT,text,pages)
  broken=feed();broken[0]['list'][0]['value']='cimb-bank-berhad'
  with self.assertRaises(ValueError):extract_roster('cimb-roster-v2:v1','ORG00417',ENDPOINT,json.dumps(broken),pages)
 def test_unregistered_feed_or_duplicate_profile_fails(self):
  from talent_ingest.adapter_registry import extract_roster
  text=json.dumps(feed())
  with self.assertRaises(ValueError):extract_roster('cimb-roster-v2:v1','ORG00417',ENDPOINT,text,[])
 def test_bnm_anchor_is_not_stable_person_identifier(self):
  from talent_ingest.adapter_registry import extract_roster
  from talent_ingest.certified_bnm import URL
  text='## BOD intro\nBoard of Directors\nCentral Bank of Malaysia Act 2009\n### Board Members\n[Jane Tan]('+URL+'#bod1)\nChairperson\n## BOD details\n'
  rows=extract_roster('bnm-roster-v2:v1','ORG00300',URL,text,[])
  self.assertEqual('',rows[0]['profile_url'])
  with self.assertRaises(ValueError):extract_roster('bnm-roster-v2:v1','ORG00300',URL,text.replace('Chairperson','Former Chairperson'),[])

import test_entity_apply as writer
from talent_ingest.source_registry import path_for
from talent_ingest.artifacts import save_snapshot
from talent_ingest.entity_apply import EntityApplyClient

class RosterWriterTests(unittest.TestCase):
 setUp=writer.EntityApplyIntegration.setUp
 def seed_before_v2(self):
  self.company=self.pb.client.request('PATCH',path_for('organisations',self.company['id']),
   {'org_id':'ORG00417','name':'CIMB Group Holdings Berhad','website':'https://www.cimb.com','leadership_url':PAGE})
  self.pb.client.request('POST',path_for('person_history'),
   {'person':self.person['id'],'company':self.company['id'],'role_title':'Unobserved existing role',
    'appointment_status':'current','start_precision':'unknown'})
 def prepare(self, actual=False):
  from talent_ingest.adapter_registry import CertifiedRoster, FIELDS
  if actual:
   from rehearse_selgate_identity import copy_capture
   from talent_ingest.artifacts import load_snapshot
   manifest=copy_capture(Path(__file__).resolve().parents[1]/'var/ingestion/runs/f9feff8077df49f69dc4ecfa73b249e8/manifest.json',self.registry.root)
   bundle=load_snapshot(manifest,now=self.now)
   endpoint_url=next(p['url'] for p in bundle['pages'] if p['url']!=PAGE)
  else:
   rows=feed();rows[0]['list'][0]['directors'][0]['title']='Jane Certified New'
   text=json.dumps(rows)
   manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id='ORG00417',website=PAGE,pages=[dict(url=PAGE,content='<div data-component="director-listing" data-service-url="'+ENDPOINT+'"></div>',fetched_at=self.now.isoformat()),dict(url=ENDPOINT,content=text,fetched_at=self.now.isoformat())],failures=[])
   endpoint_url=ENDPOINT
  endpoint=self.registry.register_endpoint(company=self.company['id'],url=endpoint_url,purpose='leadership_roster',allowed_facts=FIELDS,adapter_version='cimb-roster-v2:v1')
  source=self.registry.import_capture(endpoint['id'],manifest,now=self.now)
  adapter=CertifiedRoster(self.registry,source['id'],now=self.now)
  dispatch=EntityApplyClient(self.pb.url,self.headers['Authorization'].split(' ',1)[1],self.pb.root/'roster_dispatch')
  return adapter,dispatch
 def check_flow(self,actual=False):
  adapter,dispatch=self.prepare(actual)
  before=self.pb.client.records('people');before_history=self.pb.client.records('person_history')
  row=adapter.rows[0]
  result=adapter.apply_row(row,dispatch,actor=self.actor['id'])
  self.assertEqual('applied',result['outcome'],result)
  people=self.pb.client.records('people');history=self.pb.client.records('person_history')
  self.assertEqual(len(before)+1,len(people));self.assertEqual(len(before_history)+1,len(history))
  self.assertTrue(all(p in people for p in before))
  self.assertTrue(all(h in history for h in before_history))
  new=next(h for h in history if h['person']==result['person'])
  self.assertFalse(new.get('start_year'));self.assertEqual('current',new['appointment_status'])
  evidence=self.pb.client.records('record_evidence')
  for e in evidence:
   self.assertEqual(adapter.source_id,e['source']);self.assertEqual(row['quote'],e['quote'])
  audit=self.pb.client.records('entity_apply_audit')
  again=adapter.apply_row(row,dispatch,actor=self.actor['id'])
  self.assertEqual('existing',again['outcome']);self.assertEqual(result['person'],again['person'])
  self.assertEqual(history,self.pb.client.records('person_history'));self.assertEqual(audit,self.pb.client.records('entity_apply_audit'))
  # A partial batch processes only this row. Other canonical people/history stay untouched.
  self.assertTrue(all(p in self.pb.client.records('people') for p in before))
  return adapter,dispatch,row,result
 def test_synthetic_certified_parser_to_writer_retry_preservation(self):self.check_flow()
 @unittest.skipUnless((Path(__file__).resolve().parents[1]/'var/ingestion/runs/f9feff8077df49f69dc4ecfa73b249e8/manifest.json').exists(),'private actual CIMB capture absent')
 def test_actual_immutable_cimb_capture_to_writer(self):self.check_flow(actual=True)
 def test_wrong_subject_operation_and_modified_row_rejected(self):
  adapter,dispatch=self.prepare()
  row=dict(adapter.rows[0]);row['name_raw']='Impostor'
  with self.assertRaises(ValueError):adapter.apply_row(row,dispatch,actor=self.actor['id'])
  original=adapter.rows[0]
  operation=dict(operation='create_history',target='',fields=dict(person=self.person['id'],company=self.company['id'],role_title=original['role_title'],role_title_raw=original['role_title'],role_category=original['role_category'],appointment_status='current'))
  self.assertFalse(adapter.certify(adapter.endpoint,adapter.source,'',operation,adapter.ref(original)))

 def test_lost_responses_recover_from_audit_without_duplicate_entities(self):
  import requests
  adapter,dispatch=self.prepare()
  real_post=dispatch.session.post
  def lost(*args,**kwargs):
   response=real_post(*args,**kwargs)
   self.assertEqual(200,response.status_code,response.text)
   raise requests.Timeout('response lost after commit')
  dispatch.session.post=lost
  result=adapter.apply_row(adapter.rows[0],dispatch,actor=self.actor['id'])
  self.assertEqual('applied',result['outcome']);self.assertTrue(result['recovered_from_audit'])
  baseline={c:self.pb.client.records(c) for c in ('people','person_history','entity_apply_audit')}
  again=adapter.apply_row(adapter.rows[0],dispatch,actor=self.actor['id'])
  self.assertEqual('existing',again['outcome'])
  self.assertEqual(baseline,{c:self.pb.client.records(c) for c in baseline})

 def corrupt_disposable_history(self, adapter, dispatch, history_id, changes):
  # This deliberately creates an impossible legacy row inside the disposable PB fixture.
  # Canonical REST must remain closed after v2 activation, even to test setup.
  import sqlite3
  from contextlib import closing
  assert set(changes) <= {'role_category','verification_status'}
  self.pb.close()
  with closing(sqlite3.connect(self.pb.data/'data.db')) as db:
   with db:
    columns=','.join(f'{key}=?' for key in changes)
    db.execute(f'UPDATE person_history SET {columns} WHERE id=?',(*changes.values(),history_id))
  self.pb.start()
  self.registry.client=self.pb.client
  adapter.registry.client=self.pb.client
  adapter.resolver.client=self.pb.client
  dispatch.url=self.pb.url

 def test_existing_cross_category_or_unverified_history_is_held(self):
  adapter,dispatch,row,result=self.check_flow()
  history=next(h for h in self.pb.client.records('person_history') if h['person']==result['person'])
  for changes in [{'role_category':'management'},{'role_category':row['role_category'],'verification_status':'legacy_unverified'}]:
   self.corrupt_disposable_history(adapter,dispatch,history['id'],changes)
   outcome=adapter.apply_row(row,dispatch,actor=self.actor['id'])
   self.assertEqual('held',outcome['outcome'])

 def test_historical_or_tampered_evidence_does_not_support_existing(self):
  adapter,dispatch,row,result=self.check_flow()
  evidence=next(e for e in self.pb.client.records('record_evidence') if e.get('history') and e['field_path']=='role_title')
  for changes in [{'fact_kind':'historical'},{'fact_kind':'current','dedup_key':'tampered'}]:
   self.pb.client.request('PATCH',path_for('record_evidence',evidence['id']),changes)
   self.assertEqual('held',adapter.apply_row(row,dispatch,actor=self.actor['id'])['outcome'])
