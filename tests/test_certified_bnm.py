import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from talent_ingest.artifacts import save_snapshot, utc_now
from talent_ingest.deterministic import extract
from talent_ingest.identity import review
from talent_ingest.automated_etl import prepare, execute
from talent_ingest.pocketbase import save_snapshot as save_pb
from jev_fixtures import response

URL='https://www.bnm.gov.my/governance/bod'
INTRO='## BOD intro\n\nBoard of Directors\n\nAs set out in the Central Bank of Malaysia Act 2009, the Board oversees the Bank.\n\n'
TEXT=INTRO+'### Board Members\n\n[Jane Tan]('+URL+'#bod1)\n\nChairperson\n\n## BOD details\nFormer Director elsewhere'

class CertifiedBNM(unittest.TestCase):
    def setUp(self):
        key_patch=patch.dict('os.environ',{'TYPESAFE_API_KEY':'test-only'})
        key_patch.start();self.addCleanup(key_patch.stop)
        provider=patch('requests.post',return_value=response())
        provider.start();self.addCleanup(provider.stop)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.role={'org_id':'ORG00300','role_title':'Governor','role_category':'executive','is_current':True,'status':'active'}
        self.person={'id':'p1','full_name':'Jane Tan','revision':2,'roles':[self.role]}
        self.org={'id':'orgrecord1','org_id':'ORG00300','name':'Bank Negara Malaysia','website':'https://www.bnm.gov.my','leadership_url':URL}
    def source(self,text=TEXT,org='ORG00300',website='https://www.bnm.gov.my',date=None):
        return save_snapshot(self.root/'source',company='Bank Negara Malaysia',org_id=org,website=website,
            pages=[{'url':URL,'content':text,'fetched_at':date or utc_now()}],failures=[])
    def plan(self,people=None,org=None):
        result=extract(self.source(),'ORG00300')
        snap=save_pb(self.root/'pb','https://pb.example',{'people':people or [self.person],
            'organisations':[org or self.org],'deletions':[]})
        reconciled=review(result['attempt_path'],snap)
        return prepare(reconciled['review_path'])
    def test_add_board_keeps_executive_appointment(self):
        with patch('socket.socket',side_effect=AssertionError('network')):
            p=self.plan()
        self.assertEqual(len(p['operations']),1)
        op=p['operations'][0]
        self.assertEqual(op['operation'],'add_role')
        self.assertIsNone(op['before'])
        self.assertEqual(op['expected_roles'],[self.role])
        self.assertEqual(op['after']['role_category'],'board')
        self.assertEqual(op['after']['role_title'],'Chairperson')
    def test_same_board_title_is_noop(self):
        self.person['roles'].append(dict(self.role,role_category='board',role_title='Chairperson'))
        p=self.plan();self.assertFalse(p['operations']);self.assertEqual(p['unchanged'],['p1'])
    def test_different_or_historical_board_is_held(self):
        for current,title in [(True,'Director'),(False,'Chairperson')]:
            with self.subTest(current=current):
                self.person['roles']=[self.role,dict(self.role,role_category='board',role_title=title,is_current=current)]
                p=self.plan();self.assertFalse(p['operations']);self.assertTrue(p['held'])
    def test_name_alone_is_not_enough(self):
        self.person['roles']=[]
        self.assertFalse(self.plan()['operations'])
    def test_duplicate_names_are_held(self):
        p=self.plan(people=[self.person,dict(self.person,id='p2')]);self.assertFalse(p['operations'])
    def test_manual_record_is_held(self):
        self.person['is_manually_edited']=True;self.assertFalse(self.plan()['operations'])
    def test_registry_wrong_entity_is_rejected(self):
        with self.assertRaises(ValueError):self.plan(org=dict(self.org,name='Subsidiary'))
    def test_source_scope_and_section_boundaries(self):
        for text in [TEXT.replace('## BOD intro','## Former board'),
                     TEXT.replace('Central Bank of Malaysia Act 2009','Another company'),
                     TEXT.replace('### Board Members','### Board Members\n\n### Former Members'),
                     TEXT.replace('## BOD details','### Board Members'),
                     TEXT.replace('Chairperson','Audit Committee Member'),
                     TEXT.replace('### Board Members','### Board Members\n\nFormer members'),
                     TEXT.replace('Chairperson','Chairperson\n\nUnparsed corporate roster section')]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):extract(self.source(text),'ORG00300',dry_run=True)
    def test_same_host_wrong_org_is_rejected(self):
        with self.assertRaises(ValueError):extract(self.source(org='SUBSIDIARY'),'ORG00300',dry_run=True)
    def test_stale_capture_is_rejected(self):
        with self.assertRaises(ValueError):extract(self.source(date='2020-01-01T00:00:00Z'),'ORG00300',dry_run=True)
    def test_edited_plan_rejected_and_retry_keys_stable(self):
        p=self.plan();self.assertEqual(p,prepare(p['review_path']))
        client=Mock(url=p['pb_url'])
        p['operations'][0]['after']['role_title']='Invented CEO'
        with self.assertRaises(ValueError):execute(p,client)
        client.apply_role_decision.assert_not_called()
    def test_profile_anchor_cannot_resolve_a_different_name(self):
        self.person['full_name']='Someone Else'
        self.person['roles'][0]['source']=URL+'#bod1'
        self.assertFalse(self.plan()['operations'])
    def test_missing_current_status_is_held(self):
        self.role.pop('status')
        self.assertFalse(self.plan()['operations'])
    def test_duplicate_source_anchor_is_rejected(self):
        text=TEXT.replace('## BOD details', '[Another Person]('+URL+'#bod1)\n\nEx Officio Member\n\n## BOD details')
        with self.assertRaises(ValueError):extract(self.source(text),'ORG00300',dry_run=True)
    def test_modified_extraction_fails_source_replay(self):
        result=extract(self.source(),'ORG00300')
        path=Path(result['attempt_path']);data=json.loads(path.read_text())
        data['result']['rows'][0]['source_display_name']='Someone Else'
        path.write_text(json.dumps(data))
        snap=save_pb(self.root/'pb','https://pb.example',{'people':[self.person],'organisations':[self.org],'deletions':[]})
        with self.assertRaises(ValueError):review(path,snap)
    def test_valid_plan_revalidates_and_preserves_retry_key(self):
        p=self.plan();client=Mock(url=p['pb_url'])
        client.apply_role_decision.side_effect=[(200,{'reused':False}),(200,{'reused':True})]
        first=execute(p,client);second=execute(p,client)
        self.assertEqual(first['results'][0]['outcome'],'applied')
        self.assertEqual(second['results'][0]['outcome'],'already_applied')
        self.assertEqual(client.apply_role_decision.call_args_list[0],client.apply_role_decision.call_args_list[1])

    def test_unknown_person_not_created(self):
        self.person['full_name']='Someone Else';self.assertFalse(self.plan()['operations'])

if __name__=='__main__':unittest.main()
