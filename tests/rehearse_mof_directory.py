"""Replay an existing MOF departments capture against a disposable PB company mirror."""
import json
from pathlib import Path
from datetime import datetime,timezone
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from relational_fixture import Fixture
from talent_ingest.pocketbase import load_snapshot
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry,path_for,fingerprint
from talent_ingest.directory_adapters import certified_adapters
from talent_ingest.mof_directory import MOF_URL
from talent_ingest.company_discovery import CompanyDiscovery

ROOT=Path(__file__).resolve().parents[1]

def main():
 snapshot=load_snapshot(ROOT/'var/pb_cache/latest.json')
 capture_root=ROOT/'var/directory_sources'
 pointer=json.loads((capture_root/'mof-agencies-capture.json').read_text(encoding='utf-8'))
 pb=Fixture()
 try:
  _,synthetic=pb.seed([{'name':'full_name','type':'text'}],[])
  response=pb.client.session.delete(pb.url+path_for('organisations',synthetic[0]['id']),timeout=10)
  assert response.status_code==204
  for org in snapshot['collections']['organisations']:
   pb.client.request('POST',path_for('organisations'),{k:org.get(k,'') for k in ('id','org_id','name','website','leadership_url')})
  migrate(pb.client,dry_run=False)
  registry=SourceRegistry(pb.client,capture_root)
  before=pb.client.records('organisations')
  issuer=next(o for o in before if o['org_id']=='ORG00301')
  assert issuer['name']=='Ministry of Finance Malaysia'
  registry.put_immutable('coverage_groups',{'id':fingerprint(['group','agency'])[:15],'group_key':'agency','label':'Government agencies','selected':True})
  endpoint=registry.register_endpoint(company=issuer['id'],url=MOF_URL,purpose='cohort_list',discovery_scope='agency',adapter_version='mof-departments:v1',allowed_facts=['company','group_key','status','effective_from','effective_to'])
  now=datetime.now(timezone.utc)
  source=registry.import_capture(endpoint['id'],pointer['manifest'],now=now)
  engine=CompanyDiscovery(registry,None,adapters=certified_adapters())
  report=engine.inspect_entries(source['id'],now=now)
  assert len(report['entries'])==5
  assert report['counts']=={'held_identity':5}
  # Each entry must fail safely at identity prerequisites before reaching dispatch.
  for entry in report['entries']:
   assert entry['outcome']=='held_identity', 'new identity readiness requires explicit rehearsal expectations'
   result=engine.apply_entry(source['id'],entry['key'],actor='fixtureactor001',now=now)
   assert result['outcome']=='held_identity'
  assert before==pb.client.records('organisations')
  assert pb.client.records('coverage_memberships')==[]
  assert pb.client.records('entity_apply_audit')==[]
  report.update(snapshot_sha256=snapshot['sha256'],source_hash=source['content_sha256'],fetched_at=source['fetched_at'],companies_retained=len(before),canonical_writes=0,
    fixture_scope='company identity/website fields only; not full production restore',rehearsal=str(pb.root))
  (ROOT/'var/relational_migration/s07-mof-directory-rehearsal.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
  print(json.dumps({k:report[k] for k in ('counts','complete','companies_retained','canonical_writes','source_hash','fetched_at')}))
 finally:pb.close()

if __name__=='__main__':main()
