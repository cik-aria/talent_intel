"""Source/fact persistence against disposable PocketBase 0.22.14; no external calls."""
from datetime import datetime, timezone, timedelta
import unittest
from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for
from talent_ingest.artifacts import save_snapshot
from talent_ingest.freshness import renew, status


class SourceFreshnessIntegration(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(); self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed([{'name':'full_name','type':'text'}], [{'full_name':'Jane Tan'}])
        migrate(self.pb.client, dry_run=False)
        self.company = orgs[0]; self.person = people[0]
        self.history = self.pb.client.request('POST', path_for('person_history'), {
            'person': self.person['id'], 'company': self.company['id'], 'role_title':'Chairperson'})
        self.now = datetime.now(timezone.utc).replace(microsecond=123456)
        self.content = 'Synthetic company\nBoard members\nJane Tan — Chairperson\n'
        quote = 'Jane Tan — Chairperson'; start = self.content.index(quote)
        self.claim = {'target':{'history':self.history['id']}, 'field_path':'role_title', 'value':'Chairperson',
                      'quote':quote, 'quote_start':start, 'quote_end':start+len(quote), 'fact_kind':'current'}
        self.registry = SourceRegistry(self.pb.client, self.pb.root/'captures', certifiers={
            'synthetic:v1': lambda e,s,c,q: c == self.content and q == self.claim and e['company'] == self.company['id']})
        self.endpoint = self.registry.register_endpoint(company=self.company['id'], url='https://example.org/board',
            purpose='board', allowed_facts=['role_title'], adapter_version='synthetic:v1')

    def capture(self, when):
        manifest = save_snapshot(self.registry.root, company=self.company['name'], org_id=self.company['org_id'],
            website='https://example.org', pages=[{'url':self.endpoint['url'], 'content':self.content, 'fetched_at':when.isoformat()}], failures=[])
        return self.registry.import_capture(self.endpoint['id'], manifest, now=self.now)

    def test_replay_renewal_dedup_and_canonical_preservation(self):
        capture = self.capture(self.now-timedelta(hours=2))
        evidence = self.registry.certify(capture['id'], self.claim, now=self.now)
        verification = renew(self.registry, evidence['id'], now=self.now)
        self.assertEqual(renew(self.registry, evidence['id'], now=self.now), verification)
        self.assertEqual(self.registry.certify(capture['id'], self.claim, now=self.now), evidence)
        fresh = self.capture(self.now)
        newer = renew(self.registry, self.registry.certify(fresh['id'], self.claim, now=self.now)['id'], now=self.now)
        self.assertNotEqual(verification['valid_until'], newer['valid_until'])
        self.assertEqual(len(self.pb.client.records('sources')),2)
        self.assertEqual(len(self.pb.client.records('fact_verifications')),2)
        self.assertEqual(self.pb.client.records('person_history'),[self.history])
        self.assertEqual(status([newer], self.claim['target'], 'role_title','Chairperson',now=self.now,target_record=self.history), 'current')
        self.assertEqual(migrate(self.pb.client,dry_run=False)['actions'],[])

    def test_numeric_values_survive_pocketbase_round_trip(self):
        self.pb.client.request('PATCH', path_for('person_history', self.history['id']), {'start_year':2000})
        self.claim = {**self.claim, 'field_path':'start_year', 'value':2000.0}
        self.endpoint = self.registry.register_endpoint(company=self.company['id'], url='https://example.org/board',
            purpose='board', allowed_facts=['start_year'], adapter_version='synthetic:v1')
        capture = self.capture(self.now)
        evidence = self.registry.certify(capture['id'], self.claim, now=self.now)
        verification = renew(self.registry, evidence['id'], now=self.now)
        self.assertEqual(status([verification], self.claim['target'], 'start_year', 2000, now=self.now,target_record=self.registry.get('person_history',self.history['id'])), 'current')
        self.claim = {**self.claim, 'value':9007199254740993}
        with self.assertRaises(ValueError): self.registry.certify(capture['id'],self.claim,now=self.now)

    def test_nested_json_values_survive_pocketbase_round_trip(self):
        value = {'score':1.0, 'items':[True, None, 2.5]}
        self.pb.client.request('PATCH', path_for('person_history', self.history['id']), {'legacy_payload':value})
        self.claim = {**self.claim, 'field_path':'legacy_payload', 'value':value}
        self.endpoint = self.registry.register_endpoint(company=self.company['id'], url='https://example.org/board',
            purpose='board', allowed_facts=['legacy_payload'], adapter_version='synthetic:v1')
        capture = self.capture(self.now)
        evidence = self.registry.certify(capture['id'],self.claim,now=self.now)
        row = renew(self.registry,evidence['id'],now=self.now)
        self.assertEqual(renew(self.registry,evidence['id'],now=self.now),row)

    def test_evidence_tampering_and_repaired_endpoint_fail_closed(self):
        capture = self.capture(self.now)
        evidence = self.registry.certify(capture['id'],self.claim,now=self.now)
        self.pb.client.request('PATCH',path_for('record_evidence',evidence['id']),{'raw_value':'CEO'})
        with self.assertRaises(ValueError): renew(self.registry,evidence['id'],now=self.now)
        self.registry.set_usability(self.endpoint['id'],'needs_repair','wrong section')
        with self.assertRaises(ValueError): self.registry.certify(capture['id'],self.claim,now=self.now)
        self.assertEqual(self.pb.client.records('fact_verifications'),[])

if __name__ == '__main__': unittest.main()
