import copy
from datetime import datetime,timezone
import unittest
from unittest.mock import Mock
from talent_ingest.person_updates import plan_person

NOW=datetime(2026,9,21,tzinfo=timezone.utc)
REF={'source':'source000000001','quote':'Jane Malaysian','quote_start':0,'quote_end':14}
class PersonUpdateTests(unittest.TestCase):
    def setup_plan(self,outcome='matched'):
        obs={'entity_type':'person','name_raw':'Jane Tan','profile_url':'https://company.test/people/jane',
             'evidence':[REF]}
        target={'id':'person000000001','full_name':'Jane Tan','nationality':'','revision':2,'is_manually_edited':False}
        decision={'entity_type':'person','method':'deterministic','outcome':outcome,'contradictions':[],
                  'selected_id':target['id'] if outcome=='matched' else '', 'observation':obs,
                  'candidates':[{'id':target['id'],'revision':2}] if outcome=='matched' else [],'candidate_count':1 if outcome=='matched' else 0}
        resolver=Mock();resolver.resolve.return_value=decision;resolver.registry.get.return_value=target
        return resolver,obs,target,decision
    def test_matched_person_updates_allowed_field_without_writes(self):
        r,o,t,d=self.setup_plan();before=copy.deepcopy(t)
        result=plan_person(r,o,{'nationality':'Malaysian'},{'nationality':REF},now=NOW)
        self.assertEqual('update_person',result['operation']['operation'])
        self.assertEqual(t['id'],result['operation']['target'])
        self.assertEqual(2,result['operation']['expected_revision'])
        self.assertEqual('pending',result['certification'])
        self.assertEqual(before,t);r.persist.assert_not_called()
    def test_new_identity_proposal_does_not_allocate_id(self):
        r,o,t,d=self.setup_plan('new_candidate')
        result=plan_person(r,o,{'full_name':'Jane Tan'},{'full_name':REF},now=NOW)
        self.assertEqual('create_person',result['operation']['operation'])
        self.assertEqual('',result['operation']['target']);r.persist.assert_not_called()
        self.assertFalse(result['stage_ready'])
        self.assertTrue(result['identity_persistence_required'])
        self.assertEqual(d,result['identity_decision'])
    def test_name_variant_does_not_rename_canonical_person(self):
        r,o,t,d=self.setup_plan()
        result=plan_person(r,o,{'full_name':'Dr Jane Tan'},{'full_name':REF},now=NOW)
        self.assertEqual('held',result['outcome'])
    def test_manual_stale_ambiguous_and_model_decisions_held(self):
        for kind in ('manual','stale','uncertain','model'):
            r,o,t,d=self.setup_plan()
            if kind=='manual':t['is_manually_edited']=True
            if kind=='stale':t['revision']=3
            if kind=='uncertain':d['outcome']='uncertain'
            if kind=='model':d['method']='model_advice'
            with self.subTest(kind=kind):
                self.assertEqual('held',plan_person(r,o,{'nationality':'Malaysian'},{'nationality':REF},now=NOW)['outcome'])
    def test_photo_age_and_unbound_proofs_rejected(self):
        for fields,proofs in [({'photo_url':'x'},{'photo_url':REF}),({'age':30},{'age':REF}),
                              ({'nationality':'Malaysian'},{'nationality':dict(REF,source='source000000002')})]:
            r,o,t,d=self.setup_plan()
            self.assertEqual('held',plan_person(r,o,fields,proofs,now=NOW)['outcome'])
    def test_unchanged_value_is_noop(self):
        r,o,t,d=self.setup_plan();t['nationality']='Malaysian'
        self.assertEqual('no_change',plan_person(r,o,{'nationality':'Malaysian'},{'nationality':REF},now=NOW)['outcome'])
    def test_creation_requires_all_identity_sources_in_field_proofs(self):
        r,o,t,d=self.setup_plan('new_candidate')
        o['evidence']=[REF,dict(REF,source='source000000002')]
        self.assertEqual('held',plan_person(r,o,{'full_name':'Jane Tan'},{'full_name':REF},now=NOW)['outcome'])

    def test_new_person_without_stable_profile_held(self):
        for url in ('','https://company.test/ajax?nonce=1','http://company.test/person'):
            r,o,t,d=self.setup_plan('new_candidate');o['profile_url']=url
            self.assertEqual('held',plan_person(r,o,{'full_name':'Jane Tan'},{'full_name':REF},now=NOW)['outcome'])


class PersonResolverContractTests(unittest.TestCase):
    def fixture(self):
        import test_entity_resolution as identity_tests
        case=identity_tests.EntityResolutionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        resolver=case.resolver()
        case.client.tables['people']['person000000001']['revision']=0
        return case,resolver,identity_tests.NOW
    def test_real_resolver_search_and_read_only_proposal(self):
        case,resolver,now=self.fixture()
        before=copy.deepcopy(case.client.tables)
        result=plan_person(resolver,case.observation,{'nationality':'Malaysian'},
                           {'nationality':case.observation['evidence'][0]},now=now)
        self.assertEqual('proposed',result['outcome'])
        self.assertEqual('person000000001',result['operation']['target'])
        self.assertEqual(before,case.client.tables)
    def test_same_name_elsewhere_in_database_holds(self):
        case,resolver,now=self.fixture()
        case.client.tables['people']['person000000002']={'id':'person000000002','full_name':'Jane Tan','revision':0}
        result=plan_person(resolver,case.observation,{'nationality':'Malaysian'},
                           {'nationality':case.observation['evidence'][0]},now=now)
        self.assertEqual('held',result['outcome'])
