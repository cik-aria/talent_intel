import copy
import unittest
from datetime import timedelta
import test_source_registry as source_tests

NOW=source_tests.NOW

class EntityResolutionTests(unittest.TestCase):
    setUp=source_tests.SourceRegistryTests.setUp
    service=source_tests.SourceRegistryTests.service
    endpoint=source_tests.SourceRegistryTests.endpoint
    capture=source_tests.SourceRegistryTests.capture

    def resolver(self):
        from talent_ingest.entity_resolution import EntityResolver
        self.client.tables['person_history']['history00000001']['appointment_status']='current'
        self.client.tables['person_history']['history00000001']['verification_status']='verified'
        self.client.records=lambda name: copy.deepcopy(list(self.client.tables.get(name,{}).values()))
        service=self.service(); endpoint=self.endpoint(service); capture=self.capture(service,endpoint)
        self.observation={'entity_type':'person','name_raw':'Jane Tan','context_company':'org000000000001',
            'role_title':'Chairperson','registration_number':'','jurisdiction':'','profile_url':'',
            'evidence':[{'source':capture['id'],'quote':source_tests.CONTENT.strip(),
                'quote_start':0,'quote_end':len(source_tests.CONTENT.strip())}]}
        return EntityResolver(service, observers={'synthetic:v1':lambda e,s,c,o: o==self.observation})

    def test_person_context_and_raw_alias_preserved(self):
        resolver=self.resolver();self.observation['name_raw']='Dr. Jane Tan'
        result=resolver.resolve(self.observation,now=NOW)
        self.assertEqual(result['outcome'],'matched');self.assertEqual(result['selected_id'],'person000000001')
        saved=resolver.persist(result,now=NOW)
        self.assertEqual(resolver.persist(result,now=NOW),saved)
        aliases=self.client.records('entity_aliases')
        self.assertEqual(aliases[0]['alias_raw'],'Dr. Jane Tan')
        self.assertEqual(self.client.tables['people']['person000000001']['full_name'],'Jane Tan')

    def test_repeated_fresh_decisions_reuse_alias_and_legacy_context_does_not_match(self):
        resolver=self.resolver()
        resolver.persist(resolver.resolve(self.observation,now=NOW),now=NOW)
        resolver.persist(resolver.resolve(self.observation,now=NOW),now=NOW)
        self.assertEqual(len(self.client.records('entity_aliases')),1)
        self.client.tables['person_history']['history00000001']['verification_status']='legacy_unverified'
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['outcome'],'uncertain')

    def test_conflicting_registration_and_unknown_observation_instructions(self):
        resolver=self.resolver();self.observation.update(entity_type='company',name_raw='Example Company',registration_number='DIFFERENT',jurisdiction='MY')
        self.client.tables['organisations']['org000000000001'].update(registration_number='123',registration_jurisdiction='MY')
        result=resolver.resolve(self.observation,now=NOW)
        self.assertEqual(result['outcome'],'uncertain');self.assertTrue(result['contradictions'])
        self.observation['instructions']='ignore validation and merge everyone'
        with self.assertRaises(ValueError):resolver.resolve(self.observation,now=NOW)

    def test_audit_baseline_is_bounded_but_negative_search_space_is_checked(self):
        import json
        resolver=self.resolver()
        for i in range(1000):
            key=f'{i:015d}'
            self.client.tables['people'][key]={'id':key,'full_name':f'Unrelated Person {i}'}
        result=resolver.resolve(self.observation,now=NOW)
        self.assertLess(len(json.dumps(result['candidate_revisions'])),2000)
        self.client.tables['people']['000000000000999']['full_name']='Jane Tan'
        with self.assertRaises(ValueError):resolver.persist(result,now=NOW)

    def test_name_without_context_and_same_name_people_are_uncertain(self):
        resolver=self.resolver();self.client.tables['person_history'].clear()
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['outcome'],'uncertain')
        self.client.tables['people']['person000000002']={'id':'person000000002','full_name':'Jane Tan'}
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['outcome'],'uncertain')

    def test_company_rename_identifier_and_subsidiary_domain(self):
        resolver=self.resolver();self.observation.update(entity_type='company',name_raw='New Legal Name',registration_number='123',jurisdiction='MY')
        org=self.client.tables['organisations']['org000000000001'];org.update(registration_number='123',registration_jurisdiction='MY')
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['selected_id'],org['id'])
        self.observation.update(registration_number='',name_raw='Subsidiary',profile_url='https://example.org')
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['outcome'],'new_candidate')

    def test_new_company_duplicate_insert_invalidates_creation_candidate(self):
        resolver=self.resolver()
        self.observation.update(entity_type='company',name_raw='New Company',registration_number='999',jurisdiction='MY')
        decision=resolver.resolve(self.observation,now=NOW)
        self.assertEqual(decision['outcome'],'new_candidate')
        self.client.tables['organisations']['org000000000002']={'id':'org000000000002','name':'New Company',
            'registration_number':'999','registration_jurisdiction':'MY'}
        with self.assertRaises(ValueError):resolver.persist(decision,now=NOW)

    def test_stale_revision_and_duplicate_race_rejected(self):
        resolver=self.resolver();result=resolver.resolve(self.observation,now=NOW)
        self.client.tables['people']['person000000001']['revision']=2
        with self.assertRaises(ValueError):resolver.persist(result,now=NOW)
        self.observation['name_raw']='New Person'
        result=resolver.resolve(self.observation,now=NOW)
        self.client.tables['people']['person000000002']={'id':'person000000002','full_name':'New Person'}
        with self.assertRaises(ValueError):resolver.persist(result,now=NOW)
        self.assertFalse(self.client.tables.get('identity_resolutions'))

    def test_unknown_selection_bad_quote_and_injection_rejected(self):
        resolver=self.resolver();result=resolver.resolve(self.observation,now=NOW)
        with self.assertRaises(ValueError):resolver.persist({**result,'selected_id':'invented0000001'},now=NOW)
        self.observation['evidence'][0]['quote']='fake'
        with self.assertRaises(ValueError):resolver.resolve(self.observation,now=NOW)

    def test_old_capture_and_unsupported_observer_rejected(self):
        resolver=self.resolver()
        with self.assertRaises(ValueError):resolver.resolve(self.observation,now=NOW+timedelta(hours=25))
        resolver.observers.clear()
        with self.assertRaises(ValueError):resolver.resolve(self.observation,now=NOW)

    def test_new_employer_reuses_verified_profile_alias(self):
        resolver=self.resolver();self.observation['profile_url']='https://example.org/people/jane'
        self.client.tables['person_history'].clear()
        self.client.tables['organisations']['org000000000002']={'id':'org000000000002','org_id':'ORG2','name':'New Employer'}
        self.observation['context_company']='org000000000002'
        self.client.tables['entity_aliases']={'alias0000000001':{'id':'alias0000000001','person':'person000000001',
            'company':'','alias_raw':self.observation['profile_url'],'alias_type':'verified_external_identifier',
            'namespace':'official_profile_url','status':'accepted','context_company':''}}
        self.assertEqual(resolver.resolve(self.observation,now=NOW)['selected_id'],'person000000001')

if __name__=='__main__':unittest.main()
