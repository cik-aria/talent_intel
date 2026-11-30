import unittest
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from talent_ingest.source_registry import fingerprint, target_context
from talent_ingest.freshness import POLICY
from talent_ingest.ui_projection import build_ui_projection, REQUIRED_FIELDS

class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,9,21,tzinfo=timezone.utc)
        self.row={'id':'person000000001','full_name':'Jane <script>','revision':0}
        self.data={k:[] for k in REQUIRED_FIELDS}
        self.data['people']=[self.row]
        self.data['sources']=[{'id':'source000000001','url_canonical':'https://example.org/board','publisher':'Publisher','fetched_at':self.now.isoformat(),'capture_status':'fetched','source_kind':'web_capture'}]
        self.e={'id':'evidenc00000001','person':self.row['id'],'field_path':'full_name','raw_value':self.row['full_name'],'fact_kind':'current','target_context_fingerprint':target_context(self.row),'source':'source000000001','claim_status':'supports','quote':'Jane <script>','observed_at':self.now.isoformat()}
        self.v={'id':'verify000000001','person':self.row['id'],'field_key':'full_name','value_fingerprint':fingerprint(self.row['full_name']),'fact_kind':'current','policy_version':POLICY,'target_context_fingerprint':target_context(self.row),'verified_at':self.now.isoformat(),'valid_until':(self.now+timedelta(days=30)).isoformat(),'outcome':'confirmed','evidence':self.e['id']}
        self.data['record_evidence']=[self.e];self.data['fact_verifications']=[self.v]
    def project(self,**kw): return build_ui_projection(self.data,now=kw.pop('now',self.now),**kw)
    def fact(self,**kw): return self.project(**kw)['datasets']['people'][0]['facts'].get('full_name')
    def test_current_expiry_and_no_clock_renewal(self):
        self.assertEqual(self.fact()['status'],'current')
        self.assertEqual(self.fact(now=self.now+timedelta(days=30))['status'],'needs_refresh')
        self.assertEqual(self.fact()['verified_at'],self.v['verified_at'])
    def test_changed_value_manual_missing_and_wrong_context_unverified(self):
        # Absent from facts IS unverified now -- no placeholder is materialised for it.
        self.row['full_name']='Other';self.assertIsNone(self.fact())
        self.row['full_name']=self.e['raw_value'];self.row['is_manually_edited']=True
        self.assertIsNone(self.fact())
        self.row['is_manually_edited']=False;self.e['person']='other0000000001'
        self.assertIsNone(self.fact())
    def test_dispute_precedence(self):
        self.data['fact_verifications'].append({**self.v,'id':'dispute00000001','outcome':'disputed'})
        self.assertEqual(self.fact()['status'],'disputed')
    def test_history_no_expiry(self):
        self.v.update(fact_kind='historical',valid_until='');self.e['fact_kind']='historical'
        self.assertEqual(self.fact()['status'],'verified_historical')
        self.assertEqual(self.fact()['valid_until'],'')
    def test_no_secrets_or_unsafe_links(self):
        self.row.update(photo='secret',roles=[{'secret':'legacy'}],token='secret')
        self.data['sources'][0]['url_canonical']='javascript:alert(1)'
        p=self.project();r=p['datasets']['people'][0]
        self.assertFalse({'photo','roles','token'} & r.keys())
        self.assertEqual(r['facts']['full_name']['evidence'][0]['url'],'')
        self.assertNotIn('sources',p['datasets'])
    def test_missing_collection_rejects_and_baseline_changes(self):
        a=self.project()['baseline_fingerprint'];self.row['revision']=1
        self.assertNotEqual(a,self.project()['baseline_fingerprint'])
        del self.data['record_evidence']
        with self.assertRaises(ValueError):self.project()
    def test_operator_only_and_missing_spend_unknown(self):
        run={'run_id':'r','cycle':'2026-09','total_companies':3,'succeeded':1,'failed_terminal':1,'needs_reconciliation':1,'pending':0,'stage_completions':{},'secret':'omit'}
        self.assertEqual(self.project(run_reports=[run])['operations']['status'],'forbidden')
        op=self.project(operator=True,run_reports=[run])['operations'];self.assertEqual(op['status'],'available')
        self.assertIsNone(op['runs'][0]['spend']);self.assertNotIn('secret',op['runs'][0])
    def test_invalid_proof_time_and_unresolved_history_hold(self):
        self.data['sources'][0]['fetched_at']='bad';self.assertIsNone(self.fact())
        self.data['person_history']=[{'id':'history00000001','person':'missing','company':'missing','role_title':'Director','appointment_status':'current'}]
        self.assertIsNone(self.project()['datasets']['person_history'][0]['facts'].get('role_title'))

    def test_unsafe_website_remains_redacted_and_unknown_status_is_not_asserted(self):
        self.data['organisations']=[{'id':'company00000001','website':'javascript:alert(1)'}]
        self.data['person_history']=[{'id':'history00000001','person':self.row['id'],'company':'company00000001','appointment_status':'nonsense'}]
        self.data['source_registry']=[{'id':'endpoint0000001','usability':'nonsense'}]
        p=self.project(operator=True)
        org=p['datasets']['organisations'][0]
        self.assertEqual(org['website'],'')
        self.assertEqual(org['facts']['website']['value'],'')
        self.assertEqual(org['facts']['website']['status'],'unverified')
        self.assertEqual(p['datasets']['person_history'][0]['appointment_status'],'unknown')
        self.assertEqual(p['datasets']['source_health'][0]['usability'],'unknown')
