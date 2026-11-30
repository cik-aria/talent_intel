import unittest
from datetime import datetime,timezone
from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry,path_for
from talent_ingest.entity_resolution import EntityResolver
from talent_ingest.artifacts import save_snapshot

class EntityResolutionIntegration(unittest.TestCase):
    def setUp(self):
        self.pb=Fixture();self.addCleanup(self.pb.close)
        people,orgs=self.pb.seed([{'name':'full_name','type':'text'}],[{'full_name':'Jane Tan'}]);migrate(self.pb.client,dry_run=False)
        self.person=people[0];self.company=orgs[0];self.now=datetime.now(timezone.utc)
        self.pb.client.request('POST',path_for('person_history'),{'person':self.person['id'],'company':self.company['id'],
            'role_title':'Chairperson','appointment_status':'current','verification_status':'verified'})
        self.registry=SourceRegistry(self.pb.client,self.pb.root/'sources')
        endpoint=self.registry.register_endpoint(company=self.company['id'],url='https://example.org/board',purpose='board',allowed_facts=['full_name'],adapter_version='identity-synthetic:v1')
        text='Synthetic company board: Dr. Jane Tan, Chairperson'
        manifest=save_snapshot(self.registry.root,company=self.company['name'],org_id=self.company['org_id'],website='https://example.org',
            pages=[{'url':endpoint['url'],'fetched_at':self.now.isoformat(),'content':text}],failures=[])
        source=self.registry.import_capture(endpoint['id'],manifest,now=self.now)
        self.observation={'entity_type':'person','name_raw':'Dr. Jane Tan','context_company':self.company['id'],'role_title':'Chairperson',
            'registration_number':'','jurisdiction':'','profile_url':'','evidence':[{'source':source['id'],'quote':text,'quote_start':0,'quote_end':len(text)}]}
        self.resolver=EntityResolver(self.registry,observers={'identity-synthetic:v1':lambda e,s,c,o:c==text and o==self.observation})

    def test_persist_repeat_preserves_masters_and_exact_name(self):
        before=self.pb.client.records('people');decision=self.resolver.resolve(self.observation,now=self.now)
        saved=self.resolver.persist(decision,now=self.now)
        self.assertEqual(self.resolver.persist(decision,now=self.now),saved)
        self.assertEqual(saved['selected_person'],self.person['id'])
        self.assertEqual(self.pb.client.records('entity_aliases')[0]['alias_raw'],'Dr. Jane Tan')
        self.assertEqual(self.pb.client.records('people'),before)
        self.assertEqual(len(self.pb.client.records('identity_resolutions')),1)

    def test_model_audit_is_unresolved_and_idempotent(self):
        from unittest.mock import Mock
        from talent_ingest.identity_ai import IdentityAI
        self.observation['role_title']='Unknown Role'
        config={'enabled':True,'model':'test-sonnet-configured','token_budget':30000,'max_input_chars':24000,
            'max_output_tokens':1000,'prompt_version':'identity:v1','schema_version':1}
        transport=Mock(return_value={'result':{'outcome':'matched','selected_id':self.person['id'],
            'citations':[0],'reason':'context_match'},'usage':{'input_tokens':100,'output_tokens':50}})
        advice=IdentityAI(config,transport=transport).evaluate(self.resolver,self.observation,now=self.now)
        saved=self.resolver.persist_model(advice,now=self.now)
        self.assertEqual(saved['outcome'],'uncertain');self.assertEqual(saved['selected_person'],'')
        self.assertEqual(self.resolver.persist_model(advice,now=self.now),saved)
        self.assertEqual(self.pb.client.records('entity_aliases'),[])
        self.assertEqual(saved['usage'],{'input_tokens':100,'output_tokens':50})

    def test_new_duplicate_blocks_prepared_decision(self):
        decision=self.resolver.resolve(self.observation,now=self.now)
        self.pb.client.request('POST',path_for('people'),{'full_name':'Jane Tan'})
        with self.assertRaises(ValueError):self.resolver.persist(decision,now=self.now)
        self.assertEqual(self.pb.client.records('identity_resolutions'),[])

if __name__=='__main__':unittest.main()
