"""Rehearse actual PKNS plus SELGATE captures through the isolated transactional writer."""
import json
import shutil
from pathlib import Path
from datetime import datetime,timezone
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from relational_fixture import Fixture
from talent_ingest.pocketbase import load_snapshot
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry,path_for,fingerprint
from talent_ingest.directory_adapters import certified_adapters,PKNS_URL
from talent_ingest.company_discovery import CompanyDiscovery

ROOT=Path(__file__).resolve().parents[1]

def copy_capture(manifest_path, destination):
 # Copy immutable bytes into this isolated replay root without renewing capture clocks.
 from talent_ingest.artifacts import load_snapshot as load_capture
 manifest_path=Path(manifest_path)
 checked=load_capture(manifest_path)
 original_root=manifest_path.parents[2]
 for page in checked['pages']:
  relative=Path('blobs')/page['sha256']/'document.md'
  target=destination/relative;target.parent.mkdir(parents=True,exist_ok=True)
  shutil.copyfile(original_root/relative,target)
 target=destination/'runs'/checked['run_id']/'manifest.json'
 target.parent.mkdir(parents=True,exist_ok=True)
 shutil.copyfile(manifest_path,target)
 assert target.read_bytes()==manifest_path.read_bytes()
 return str(target)


def main():
 snapshot=load_snapshot(ROOT/'var/pb_cache/latest.json')
 capture_root=ROOT/'var/directory_sources'
 pointer=json.loads((capture_root/'pkns-capture.json').read_text(encoding='utf-8'))
 pb=Fixture(hooks=ROOT/'pb_hooks/talent_entity_apply.pb.js')
 try:
  capture_root=pb.root/'captures'
  pointer['manifest']=copy_capture(pointer['manifest'],capture_root)
  _,synthetic=pb.seed([{'name':'full_name','type':'text'}],[])
  response=pb.client.session.delete(pb.url+path_for('organisations',synthetic[0]['id']),timeout=10)
  assert response.status_code==204
  for org in snapshot['collections']['organisations']:
   pb.client.request('POST',path_for('organisations'),{k:org.get(k,'') for k in ('id','org_id','name','website','leadership_url')})
  migrate(pb.client,dry_run=False)
  pb.client.request('POST',path_for('entity_write_state'),{'id':'v2state00000001','mode':'legacy','generation':0})
  registry=SourceRegistry(pb.client,capture_root)
  before=pb.client.records('organisations')
  issuer=next(o for o in before if o['org_id']=='ORG00816')
  assert issuer['name']=='PKNS'
  registry.put_immutable('coverage_groups',{'id':fingerprint(['group','state_glc'])[:15],'group_key':'state_glc','label':'State GLC','selected':True})
  endpoint=registry.register_endpoint(company=issuer['id'],url=PKNS_URL,purpose='cohort_list',discovery_scope='state_glc',adapter_version='pkns-subsidiaries:v1',allowed_facts=['name','company','group_key','status','effective_from','effective_to'])
  now=datetime.now(timezone.utc)
  source=registry.import_capture(endpoint['id'],pointer['manifest'],now=now)
  from talent_ingest.entity_apply import EntityApplyClient
  pb.client.request('POST','/api/collections',{'name':'pipeline_services','type':'auth','schema':[{'name':'enabled','type':'bool'}],
   'options':{'allowEmailAuth':True,'allowUsernameAuth':False,'minPasswordLength':8},'listRule':None,'viewRule':None,'createRule':None,'updateRule':None,'deleteRule':None})
  actor=pb.client.request('POST',path_for('pipeline_services'),{'email':'service@example.org','password':'Fixture-Service-123','passwordConfirm':'Fixture-Service-123','enabled':True})
  import requests
  auth=requests.post(pb.url+'/api/collections/pipeline_services/auth-with-password',json={'identity':'service@example.org','password':'Fixture-Service-123'},timeout=10);auth.raise_for_status()
  registry.client.request('PATCH',path_for('entity_write_state','v2state00000001'),{'mode':'v2_rehearsal'})
  identity_pointer=json.loads((ROOT/'var/directory_sources/fund_state_workstream/selgate-identity-capture.json').read_text(encoding='utf-8'))
  identity_pointer['manifest']=copy_capture(identity_pointer['manifest'],capture_root)
  legal_endpoint=registry.register_endpoint(company=issuer['id'],url=identity_pointer['url'],purpose='company_identity',adapter_version='selgate-legal:v1',allowed_facts=['registration_number','registration_jurisdiction'])
  legal=registry.import_capture(legal_endpoint['id'],identity_pointer['manifest'],now=now)
  engine=CompanyDiscovery(registry,EntityApplyClient(pb.url,auth.json()['token'],pb.root/'dispatch'))
  analysis=engine.analyse(source['id'],now=now)
  row=next(r for r in analysis['rows'] if r['name_raw']=='SELGATE CORPORATION SDN BHD')
  report=engine.inspect_entries(source['id'],now=now,enrichments={row['key']:legal['id']})
  assert report['counts']=={'held_identity':11,'new_candidate':1}
  result=engine.apply_entry(source['id'],row['key'],actor=actor['id'],now=now,identity_source=legal['id'])
  assert result['outcome']=='applied',result
  again=engine.apply_entry(source['id'],row['key'],actor=actor['id'],now=now,identity_source=legal['id'])
  assert again['outcome']=='already_applied'
  after=pb.client.records('organisations')
  assert len(after)==len(before)+1
  by_id={o['id']:o for o in after}
  assert all(by_id[o['id']]==o for o in before)
  created=by_id[result['company']]
  assert created['id']!=issuer['id'] and by_id[issuer['id']]==issuer
  assert created['registration_number']=='190684-D' and created['scan_enabled']
  assert len(pb.client.records('coverage_memberships'))==1
  assert len(pb.client.records('entity_apply_audit'))==2
  for evidence in pb.client.records('record_evidence'):
   expected=legal['id'] if evidence['field_path'] in ('registration_number','registration_jurisdiction') else source['id']
   assert evidence['source']==expected
  report.update(snapshot_sha256=snapshot['sha256'],source_hash=source['content_sha256'],fetched_at=source['fetched_at'],companies_retained=len(before),canonical_writes=2,companies_after=len(after),legal_source_hash=legal['content_sha256'],replay_unchanged=True,
    fixture_scope='company identity/website fields only; not full production restore',rehearsal=str(pb.root))
  (ROOT/'var/relational_migration/s07-selgate-identity-rehearsal.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
  print(json.dumps({k:report[k] for k in ('counts','complete','companies_retained','canonical_writes','source_hash','fetched_at')}))
 finally:pb.close()

if __name__=='__main__':main()
