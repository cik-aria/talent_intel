import copy
from datetime import date
import unittest
from talent_ingest.risk_records import plan_risk

PERSON = 'person000000001'
COMPANY = 'org000000000001'


class RiskPlanTests(unittest.TestCase):
    def observation(self, **changes):
        value = dict(case_status='alleged', person=PERSON, company=COMPANY,
                     category='governance', summary='Anonymous tip alleges a conflict of interest.',
                     case_id='', evidence=[{'source': 'source000000001',
                     'quote': 'An anonymous tip alleges', 'quote_start': 0, 'quote_end': 24}])
        value.update(changes)
        return value

    def case(self, **changes):
        value = dict(id='risk00000000001', person=PERSON, company=COMPANY, category='governance',
                     case_status='alleged', revision=2, is_manually_edited=False)
        value.update(changes)
        return value

    def plan(self, observation=None, cases=None):
        return plan_risk(observation or self.observation(), cases or [], as_of=date(2026, 9, 21))

    # ---- new case creation ----

    def test_new_allegation_is_a_proposal(self):
        result = self.plan()
        self.assertEqual('proposed', result['outcome'])
        op = result['operation']
        self.assertEqual('record_risk', op['operation'])
        self.assertEqual('', op['target'])
        self.assertEqual(0, op['expected_revision'])
        self.assertEqual('alleged', op['fields']['case_status'])
        self.assertEqual(PERSON, op['fields']['person'])
        self.assertEqual(COMPANY, op['fields']['company'])

    def test_new_case_must_start_as_alleged(self):
        for status in ('investigating', 'confirmed_finding', 'dismissed', 'resolved'):
            result = self.plan(self.observation(case_status=status))
            self.assertEqual('held', result['outcome'], status)
            self.assertEqual('new_case_must_start_as_alleged', result['reason'])

    def test_duplicate_non_terminal_case_same_category_requires_explicit_id(self):
        existing = [self.case()]
        result = self.plan(self.observation(), existing)
        self.assertEqual('held', result['outcome'])
        self.assertEqual('possible_duplicate_case_requires_explicit_id', result['reason'])

    def test_dismissed_or_resolved_case_does_not_block_a_new_unrelated_allegation(self):
        for status in ('dismissed', 'resolved'):
            existing = [self.case(case_status=status)]
            result = self.plan(self.observation(), existing)
            self.assertEqual('proposed', result['outcome'], status)

    def test_different_category_does_not_collide(self):
        existing = [self.case(category='safety')]
        result = self.plan(self.observation(), existing)
        self.assertEqual('proposed', result['outcome'])

    def test_person_only_or_company_only_case_is_valid(self):
        for changes in ({'company': ''}, {'person': ''}):
            result = self.plan(self.observation(**changes))
            self.assertEqual('proposed', result['outcome'], changes)

    def test_no_entity_relation_held(self):
        result = self.plan(self.observation(person='', company=''))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('risk_needs_entity_relation', result['reason'])

    # ---- explicit case transitions ----

    def test_explicit_transition_from_alleged_to_investigating(self):
        existing = [self.case()]
        obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('proposed', result['outcome'])
        op = result['operation']
        self.assertEqual('risk00000000001', op['target'])
        self.assertEqual(2, op['expected_revision'])
        self.assertEqual('investigating', op['fields']['case_status'])
        self.assertEqual(PERSON, op['fields']['person'])  # resupplied unchanged, already verified equal to target

    def test_direct_alleged_to_resolved_is_an_unsupported_transition(self):
        existing = [self.case()]
        obs = self.observation(case_status='resolved', case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('held', result['outcome'])
        self.assertEqual('unsupported_case_status_transition', result['reason'])

    def test_finding_reachable_from_alleged_or_investigating_not_from_dismissed(self):
        for prior, ok in (('alleged', True), ('investigating', True), ('dismissed', False)):
            existing = [self.case(case_status=prior)]
            obs = self.observation(case_status='confirmed_finding', case_id='risk00000000001', expected_revision=2)
            result = self.plan(obs, existing)
            self.assertEqual('proposed' if ok else 'held', result['outcome'], prior)

    def test_terminal_cases_accept_no_further_transition(self):
        for status in ('dismissed', 'resolved'):
            existing = [self.case(case_status=status)]
            obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=2)
            result = self.plan(obs, existing)
            self.assertEqual('held', result['outcome'], status)
            self.assertEqual('unsupported_case_status_transition', result['reason'])

    def test_same_status_reobservation_is_existing_not_proposed(self):
        existing = [self.case()]
        before = copy.deepcopy(existing[0])
        obs = self.observation(case_status='alleged', case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('existing', result['outcome'])
        self.assertEqual('risk00000000001', result['case_id'])
        self.assertEqual(before, existing[0])  # input untouched

    def test_manual_case_protected(self):
        existing = [self.case(is_manually_edited=True)]
        obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=2)
        self.assertEqual('held', self.plan(obs, existing)['outcome'])

    def test_stale_revision_held(self):
        existing = [self.case()]
        obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=1)
        self.assertEqual('held', self.plan(obs, existing)['outcome'])

    def test_category_cannot_be_reassigned_through_a_transition(self):
        existing = [self.case()]
        obs = self.observation(case_status='investigating', category='safety',
                                case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('held', result['outcome'])
        self.assertEqual('case_category_cannot_be_reassigned', result['reason'])

    def test_subject_mismatch_on_explicit_case_held(self):
        existing = [self.case(person='person000000002')]
        obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('held', result['outcome'])
        self.assertEqual('case_subject_mismatch', result['reason'])

    def test_case_id_not_matching_subject_scope_held(self):
        # case_id belongs to a DIFFERENT person/company pairing entirely.
        existing = [self.case(id='risk00000000001', company='org000000000002')]
        obs = self.observation(case_status='investigating', case_id='risk00000000001', expected_revision=2)
        result = self.plan(obs, existing)
        self.assertEqual('held', result['outcome'])
        self.assertEqual('case_subject_mismatch', result['reason'])

    def test_unknown_case_id_held(self):
        obs = self.observation(case_status='investigating', case_id='risk00000000099', expected_revision=2)
        self.assertEqual('held', self.plan(obs, [self.case()])['outcome'])

    # ---- structural / evidence validation ----

    def test_no_evidence_or_invalid_evidence_held(self):
        for obs in (self.observation(evidence=[]), self.observation(evidence=[{'source': 'x'}])):
            self.assertEqual('held', self.plan(obs)['outcome'])

    def test_missing_category_or_summary_held(self):
        for obs in (self.observation(category=''), self.observation(summary='   ')):
            self.assertEqual('held', self.plan(obs)['outcome'])

    def test_unsupported_case_status_value_held(self):
        result = self.plan(self.observation(case_status='closed'))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('explicit_case_status_required', result['reason'])

    def test_future_event_date_held(self):
        result = self.plan(self.observation(event_date='2030-01-01'))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('event_date_cannot_be_future', result['reason'])

    def test_malformed_event_date_held(self):
        result = self.plan(self.observation(event_date='not-a-date'))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('valid_event_date_required', result['reason'])

    def test_partial_precision_event_date_is_accepted(self):
        result = self.plan(self.observation(event_date='2020'))
        self.assertEqual('proposed', result['outcome'])
        fields = result['operation']['fields']
        self.assertEqual('year', fields['event_precision'])
        self.assertNotIn('event_month', fields)
        self.assertNotIn('event_day', fields)

    def test_invalid_related_id_held(self):
        self.assertEqual('held', self.plan(self.observation(person='not-an-id'))['outcome'])

    def test_unsupported_observation_fields_held(self):
        obs = self.observation()
        obs['unexpected'] = 'x'
        self.assertEqual('held', self.plan(obs)['outcome'])

    def test_invalid_risk_snapshot_held(self):
        malformed = [{'id': 'not-a-valid-id'}]
        self.assertEqual('held', self.plan(self.observation(), malformed)['outcome'])

    def test_baseline_fingerprint_independent_of_case_order(self):
        cases = [self.case(id='risk00000000001'), self.case(id='risk00000000002', category='safety')]
        first = self.plan(self.observation(company='org000000000009'), cases)
        second = self.plan(self.observation(company='org000000000009'), list(reversed(cases)))
        self.assertEqual(first['baseline_fingerprint'], second['baseline_fingerprint'])


if __name__ == '__main__':
    unittest.main()
