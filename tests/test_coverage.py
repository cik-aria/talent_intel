import unittest
from datetime import datetime,timezone

class CoverageTests(unittest.TestCase):
 def api(self):
  from talent_ingest.coverage import parse_inventory,reconcile_scope,scan_jobs,membership_operation
  return parse_inventory,reconcile_scope,scan_jobs,membership_operation
 def test_seed_joins_only_ids_and_retains_unclassified(self):
  parse,reconcile,_,_=self.api()
  inventory=parse('## P1\n| ORG1 | Old Name | GLC (Bursa 100) | x | x | x |\n## REVIEW\n| ORG2 | Other | Unclassified | x | x | x |')
  plan=reconcile(inventory,[{'id':'company00000001','org_id':'ORG1','name':'Renamed'}, {'id':'company00000002','org_id':'ORG2','name':'Other'},{'id':'company00000003','org_id':'NEW','name':'New'}])
  self.assertEqual(plan['selected'],1);self.assertEqual(plan['retained_outside_scope'],2)
  self.assertEqual(plan['rows'][0]['groups'],['bursa_top100','glc'])
  self.assertEqual(len(plan['classification_queue']),2)
 def test_overlap_one_job_and_unrelated_employer_excluded(self):
  _,_,jobs,_=self.api();now=datetime(2026,9,21,tzinfo=timezone.utc)
  groups=[{'group_key':'glc','selected':True},{'group_key':'bursa_top100','selected':True}]
  members=[{'company':'a','group_key':g,'status':'verified'} for g in ('glc','bursa_top100')]
  result=jobs([{'id':'a'},{'id':'b'}],members,groups,now=now)
  self.assertEqual(len(result),1);self.assertEqual(result[0]['company'],'a')
 def test_exit_one_group_then_all_and_reentry(self):
  _,_,jobs,operation=self.api();now=datetime(2026,9,21,tzinfo=timezone.utc)
  companies=[{'id':'company00000001'}];groups=[{'group_key':'glc','selected':True},{'group_key':'bursa_top100','selected':True}]
  members=[{'id':'member000000001','company':companies[0]['id'],'group_key':'glc','status':'ended','effective_to':'2026-09-20T00:00:00Z','revision':1},
   {'id':'member000000002','company':companies[0]['id'],'group_key':'bursa_top100','status':'verified'}]
  self.assertEqual(len(jobs(companies,members,groups,now=now)),1)
  members[1]['status']='ended';self.assertEqual(jobs(companies,members,groups,now=now),[])
  op=operation(companies[0]['id'],'glc','verified',members,effective_at=now.isoformat())
  self.assertEqual(op['target'],'member000000001');self.assertEqual(op['fields']['effective_to'],'')
 def test_membership_dates_and_future_exit(self):
  from talent_ingest.coverage import active,membership_operation
  member={'id':'member000000001','company':'a','group_key':'glc','status':'verified','effective_from':'2026-09-01T00:00:00Z'}
  op=membership_operation('a','glc','ended',[member],effective_at='2026-10-01T00:00:00Z')
  ended={**member,**op['fields']}
  self.assertTrue(active(ended,datetime(2026,9,21,tzinfo=timezone.utc)))
  self.assertFalse(active(ended,datetime(2026,10,1,tzinfo=timezone.utc)))
  with self.assertRaises(ValueError):membership_operation('a','glc','ended',[member],effective_at='2026-08-01T00:00:00Z')
  with self.assertRaises(ValueError):membership_operation('a','glc','verified',[ended],effective_at='2026-09-21T00:00:00Z')
  with self.assertRaises(ValueError):membership_operation('a','glc','verified',[ended],effective_at=None)
 def test_catalog_registration_holds_missing_issuer(self):
  from talent_ingest.coverage import register_catalogue
  class Client:
   def records(self,collection):return [{'id':'native','org_id':'ISSUER'}]
  class Registry:
   client=Client()
   def register_endpoint(self,**kwargs):return {'id':'endpoint',**kwargs}
  rows=[{'key':'present','issuer_org_id':'ISSUER','group_key':'glc','url':'https://example.org/list'},
        {'key':'missing','issuer_org_id':None,'group_key':'glc','url':'https://example.org/other'}]
  result=register_catalogue(Registry(),rows)
  self.assertEqual(len(result['registered']),1);self.assertEqual(len(result['held']),1)
  self.assertEqual(result['registered'][0]['adapter_version'],'unconfigured-directory')
  rows[0]['adapter_version']='pkns-subsidiaries:v1'
  self.assertEqual(register_catalogue(Registry(),rows)['registered'][0]['adapter_version'],'pkns-subsidiaries:v1')
 def test_ambiguous_org_id_rejected(self):
  parse,reconcile,_,_=self.api()
  with self.assertRaises(ValueError):reconcile(parse('## P1\n| ORG1 | Name | GLIC | x | x | x |'),[{'id':'a','org_id':'ORG1'},{'id':'b','org_id':'ORG1'}])

if __name__=='__main__':unittest.main()
