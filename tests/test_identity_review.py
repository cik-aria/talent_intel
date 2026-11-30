import importlib
from pathlib import Path
import unittest

class IdentityReview(unittest.TestCase):
    def setUp(self):
        self.assertTrue((Path(__file__).resolve().parents[1]/'talent_ingest/identity.py').exists(),'identity module missing')
        self.module=importlib.import_module('talent_ingest.identity')
    def row(self):
        return {'source_display_name':'Datuk Example Person','source_position':'Director','section':'board','source_profile_url':'https://example.org/person','evidence':{}}
    def person(self,name='Example Person',source='',title='Director'):
        return {'full_name':name,'name_honorifics':'Datuk','roles':[{'org_id':'ORG00417','role_title':title,'role_category':'board','is_current':True,'status':'active','source':source}]}
    def test_honorific_name_and_unchanged_role(self):
        r=self.module.match_rows([self.row()],{'person':self.person()},'ORG00417')[0]
        self.assertEqual(r['candidate_person_ref'],'person');self.assertEqual(r['proposed_action'],'no_change')
    def test_conflicting_name_and_url_stay_ambiguous(self):
        r=self.module.match_rows([self.row()],{'first':self.person(),'second':self.person('Different Person','https://example.org/person')},'ORG00417')[0]
        self.assertEqual(r['identity_status'],'ambiguous');self.assertNotIn('candidate_person_ref',r)
    def test_title_change_preserves_before_after(self):
        r=self.module.match_rows([self.row()],{'person':self.person(title='Old Title')},'ORG00417')[0]
        self.assertEqual(r['proposed_action'],'review_title_change');self.assertEqual(r['before_roles'][0]['role_title'],'Old Title')
    def test_no_fuzzy_match(self):
        r=self.module.match_rows([self.row()],{'person':self.person('Example Other Person')},'ORG00417')[0]
        self.assertEqual(r['identity_status'],'unmatched')
    def test_duplicate_names_across_organisations_remain_ambiguous(self):
        other=self.person();other['roles'][0]['org_id']='OTHER'
        r=self.module.match_rows([self.row()],{'first':self.person(),'second':other},'ORG00417')[0]
        self.assertEqual(r['identity_status'],'ambiguous')
    def test_ended_role_is_not_updated(self):
        person=self.person();person['roles'][0].update(is_current=False,status='ended')
        r=self.module.match_rows([self.row()],{'person':person},'ORG00417')[0]
        self.assertEqual(r['proposed_action'],'review_role_addition');self.assertEqual(r['before_roles'],[])

    def test_ambiguity_propagates_between_sections(self):
        board=self.row();management=dict(board,section='management',source_profile_url='https://example.org/management/person')
        people={'first':self.person(),'second':self.person('Different Person',management['source_profile_url'])}
        result=self.module.match_rows([board,management],people,'ORG00417')
        self.assertEqual([r['identity_status'] for r in result],['ambiguous','ambiguous'])

    def test_review_dry_run_and_execution_preserve_people(self):
        import test_deterministic_extraction as fixtures
        import json
        fixture=fixtures.DeterministicExtraction();fixture.setUp();self.addCleanup(fixture.doCleanups)
        extraction=fixture.module.extract(fixture.snapshot(),'ORG00417')
        people=fixture.root/'people';people.mkdir()
        person=people/'person.json';person.write_text(json.dumps(self.person()),encoding='utf-8')
        from pb_fixtures import from_people
        cache=from_people(people)
        before={p:p.read_bytes() for p in fixture.root.rglob('*') if p.is_file()}
        self.module.review(extraction['attempt_path'],cache,dry_run=True)
        self.assertEqual(before,{p:p.read_bytes() for p in fixture.root.rglob('*') if p.is_file()})
        result=self.module.review(extraction['attempt_path'],cache)
        self.assertEqual(person.read_bytes(),before[person])
        self.assertTrue(Path(result['review_path']).exists())
        self.assertEqual(result['checks']['database_update'],'not_applied')

    def test_modified_extraction_cannot_generate_proposals(self):
        import test_deterministic_extraction as fixtures
        import json
        fixture=fixtures.DeterministicExtraction();fixture.setUp();self.addCleanup(fixture.doCleanups)
        extraction=fixture.module.extract(fixture.snapshot(),'ORG00417')
        path=Path(extraction['attempt_path']);data=json.loads(path.read_text(encoding='utf-8'))
        data['result']['rows'][0]['source_position']='Invented CEO'
        path.write_text(json.dumps(data),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'verified evidence'):
            self.module.review(path,fixture.root,dry_run=True)

    def test_management_role_does_not_replace_confirmed_board_role(self):
        board=self.row();management=dict(board,section='management',source_position='CEO')
        result=self.module.match_rows([board,management],{'person':self.person()},'ORG00417')
        self.assertEqual(result[0]['proposed_action'],'no_change')
        self.assertEqual(result[1]['proposed_action'],'review_role_scope')

    def test_two_source_titles_cannot_replace_one_role(self):
        first=self.row();second=dict(first,source_position='Chairperson')
        result=self.module.match_rows([first,second],{'person':self.person()},'ORG00417')
        self.assertEqual(result[0]['proposed_action'],'no_change')
        self.assertEqual(result[1]['proposed_action'],'review_multiple_roles')

if __name__=='__main__':unittest.main()
