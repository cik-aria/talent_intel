"""Coverage-only fresh PB mirror rehearsal; never connects a writer to production."""
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from relational_fixture import Fixture
from talent_ingest.pocketbase import load_snapshot
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry,path_for
from talent_ingest.coverage import parse_inventory,seed_scope,scan_jobs,register_catalogue
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1]

def main():
 snapshot=load_snapshot(ROOT/'var/pb_cache/latest.json')
 original=snapshot['collections']['organisations']
 inventory=parse_inventory((ROOT/'docs/plans/2026-09-20-company-coverage-inventory.md').read_text(encoding='utf-8-sig'))
 pb=Fixture()
 try:
  _,synthetic=pb.seed([{'name':'full_name','type':'text'}],[])
  response=pb.client.session.delete(pb.url+path_for('organisations',synthetic[0]['id']),timeout=10)
  assert response.status_code==204
  for org in original:
   pb.client.request('POST',path_for('organisations'),{k:org.get(k,'') for k in ('id','org_id','name','website','leadership_url')})
  migrate(pb.client,dry_run=False)
  registry=SourceRegistry(pb.client,pb.root/'captures')
  before={o['id']:{k:o.get(k,'') for k in ('org_id','name','website','leadership_url')} for o in pb.client.records('organisations')}
  first=seed_scope(registry,inventory,apply=True)
  members=pb.client.records('coverage_memberships');receipts=pb.client.records('coverage_seed_receipts')
  second=seed_scope(registry,inventory,apply=True)
  assert first==second
  assert members==pb.client.records('coverage_memberships')
  assert receipts==pb.client.records('coverage_seed_receipts')
  orgs=pb.client.records('organisations')
  assert before=={o['id']:{k:o.get(k,'') for k in ('org_id','name','website','leadership_url')} for o in orgs}
  assert not first['held_manual']
  assert sum(o['scan_enabled'] for o in orgs)==first['selected']
  jobs=scan_jobs(orgs,members,pb.client.records('coverage_groups'),now=datetime.now(timezone.utc))
  assert len(jobs)==first['selected']
  for key,word in [('ORG00401','khazanah'),('ORG00300','negara')]:
   assert any(o['org_id']==key and word in o['name'].lower() for o in orgs),'catalogue issuer mapping needs review'
  catalogue=json.loads((ROOT/'config/company_source_catalogue.json').read_text())
  registered=register_catalogue(registry,catalogue['sources'])
  report={'snapshot_sha256':snapshot['sha256'],'snapshot_fetched_at':snapshot['fetched_at'],
    'scope':'coverage fields only; not full production restore','companies_retained':len(orgs),
    'selected':first['selected'],'outside':first['retained_outside_scope'],'classification_queue':len(first['classification_queue']),
    'memberships':len(members),'jobs':len(jobs),'receipts':len(receipts),'repeat_unchanged':True,'identity_fields_unchanged':True,
    'catalogue_registered_pending':len(registered['registered']),'catalogue_held':registered['held'],'rehearsal':str(pb.root)}
  (ROOT/'var/relational_migration/s07-coverage-rehearsal.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
  print(json.dumps({k:v for k,v in report.items() if k!='rehearsal'}))
 finally:pb.close()

if __name__=='__main__':main()
