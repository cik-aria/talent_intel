import unittest
from unittest.mock import Mock
import test_entity_resolution as entities
NOW=entities.NOW

class IdentityAITests(unittest.TestCase):
    setUp=entities.EntityResolutionTests.setUp
    service=entities.EntityResolutionTests.service
    endpoint=entities.EntityResolutionTests.endpoint
    capture=entities.EntityResolutionTests.capture
    resolver=entities.EntityResolutionTests.resolver

    def ai(self,transport=None,**changes):
        from talent_ingest.identity_ai import IdentityAI
        config={'enabled':True,'model':'test-sonnet-configured','token_budget':30000,'max_input_chars':24000,
            'max_output_tokens':1000,'prompt_version':'identity:v1','schema_version':1}
        config.update(changes)
        return IdentityAI(config,transport=transport)

    def uncertain(self):
        resolver=self.resolver();self.client.tables['person_history'].clear()
        return resolver

    def answer(self,**changes):
        result={'outcome':'uncertain','selected_id':'','citations':[0],'reason':'insufficient_evidence'}
        result.update(changes)
        return {'result':result,'usage':{'input_tokens':100,'output_tokens':50}}

    def test_disabled_zero_budget_never_calls_provider(self):
        resolver=self.uncertain();transport=Mock()
        for config in [{'enabled':False},{'token_budget':0}]:
            result=self.ai(transport,**config).evaluate(resolver,self.observation,now=NOW)
            self.assertEqual(result['outcome'],'uncertain')
        transport.assert_not_called()

    def test_no_provider_paths_return_persistable_decisions(self):
        for options in [{'enabled':False},{'token_budget':0},{'token_budget':1}]:
            self.setUp()
            resolver=self.uncertain();transport=Mock()
            result=self.ai(transport,**options).evaluate(resolver,self.observation,now=NOW)
            self.assertEqual(resolver.persist(result,now=NOW)['outcome'],'uncertain')
            transport.assert_not_called()
        self.setUp()
        resolver=self.resolver();transport=Mock()
        result=self.ai(transport).evaluate(resolver,self.observation,now=NOW)
        self.assertEqual(resolver.persist(result,now=NOW)['outcome'],'matched')
        transport.assert_not_called()

    def test_unknown_id_citation_and_write_instruction_rejected(self):
        resolver=self.uncertain()
        for change in [{'outcome':'matched','selected_id':'invented0000001'}, {'citations':[99]}, {'sql':'DELETE people'}, {'citations':[True]}]:
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.ai(Mock(return_value=self.answer(**change))).evaluate(resolver,self.observation,now=NOW)

    def test_model_match_is_advisory_without_independent_proof(self):
        resolver=self.uncertain()
        result=self.ai(Mock(return_value=self.answer(outcome='matched',selected_id='person000000001',reason='context_match'))).evaluate(resolver,self.observation,now=NOW)
        self.assertEqual(result['outcome'],'uncertain');self.assertEqual(result['suggested_id'],'person000000001')
        saved=resolver.persist_model(result,now=NOW)
        self.assertEqual(saved['outcome'],'uncertain');self.assertEqual(saved['selected_person'],'')
        self.assertFalse(self.client.tables.get('entity_aliases'))

    def test_provider_failure_charges_reservation_and_bounded_input(self):
        resolver=self.uncertain();transport=Mock(side_effect=RuntimeError('provider failure'));ai=self.ai(transport,token_budget=30000)
        with self.assertRaises(RuntimeError):ai.evaluate(resolver,self.observation,now=NOW)
        self.assertGreater(ai.spent_tokens,0)
        with self.assertRaises(ValueError):self.ai(transport,max_input_chars=1).evaluate(resolver,self.observation,now=NOW)

    def test_stale_model_decision_cannot_persist(self):
        resolver=self.uncertain();result=self.ai(Mock(return_value=self.answer())).evaluate(resolver,self.observation,now=NOW)
        self.client.tables['people']['person000000001']['revision']=7
        with self.assertRaises(ValueError):resolver.persist_model(result,now=NOW)

    def test_no_candidate_allows_new_candidate_not_creation(self):
        resolver=self.uncertain();self.observation['name_raw']='New Person'
        result=self.ai(Mock(return_value=self.answer(outcome='new_candidate',reason='no_candidate'))).evaluate(resolver,self.observation,now=NOW)
        resolver.persist_model(result,now=NOW)
        self.assertEqual(result['outcome'],'new_candidate');self.assertEqual(len(self.client.tables['people']),1)

if __name__=='__main__':unittest.main()
