import copy
from datetime import date
import unittest
from talent_ingest.history_updates import plan_history

PERSON='person000000001'
COMPANY='org000000000001'
class HistoryPlanTests(unittest.TestCase):
    def observation(self, **changes):
        value=dict(event='appointment',person=PERSON,company=COMPANY,role_title='Director',
                   effective_date='2026-09-01',episode_id='',evidence=[{'source':'source000000001',
                   'quote':'Jane appointed Director','quote_start':0,'quote_end':23}])
        value.update(changes)
        return value
    def row(self, **changes):
        value=dict(id='history00000001',person=PERSON,company=COMPANY,role_title='Director',
                   start_year=2026,start_month=9,start_day=1,start_precision='day',
                   appointment_status='current',revision=2,is_manually_edited=False)
        value.update(changes)
        return value
    def plan(self, observation=None, rows=None):
        return plan_history(observation or self.observation(), rows or [], as_of=date(2026,9,21))
    def test_new_and_future_are_proposals_only(self):
        self.assertEqual('create_history',self.plan()['operation']['operation'])
        future=self.plan(self.observation(effective_date='2026-10-01'))
        self.assertEqual('future',future['operation']['fields']['appointment_status'])
        self.assertEqual('pending',future['certification'])
    def test_exact_episode_reused_and_inputs_unchanged(self):
        row=self.row();before=copy.deepcopy(row)
        result=self.plan(rows=[row])
        self.assertEqual('existing',result['outcome'])
        self.assertEqual(row['id'],result['episode_id'])
        self.assertEqual(before,row)
    def test_title_change_not_new_episode(self):
        result=self.plan(rows=[self.row(role_title='Chairman')])
        self.assertEqual('held',result['outcome'])
    def test_unknown_start_and_duplicate_candidates_held(self):
        self.assertEqual('held',self.plan(rows=[self.row(start_precision='year',start_day=0,start_month=0)])['outcome'])
        self.assertEqual('held',self.plan(rows=[self.row(),self.row(id='history00000002')])['outcome'])
    def test_different_company_does_not_reassign_person(self):
        result=self.plan(rows=[self.row(company='org000000000002')])
        self.assertEqual(PERSON,result['operation']['fields']['person'])
        self.assertEqual(COMPANY,result['operation']['fields']['company'])
    def test_repeated_tenure_requires_closed_prior_episode(self):
        self.assertEqual('held',self.plan(self.observation(effective_date='2026-09-15'),[self.row()])['outcome'])
        row=self.row(appointment_status='ended',end_year=2026,end_month=9,end_day=10,end_precision='day')
        self.assertEqual('proposed',self.plan(self.observation(effective_date='2026-09-15'),[row])['outcome'])
    def test_explicit_departure_needs_episode_and_date(self):
        obs=self.observation(event='departure',effective_date='2026-09-20')
        self.assertEqual('held',self.plan(obs,[self.row()])['outcome'])
        obs['episode_id']='history00000001';obs['expected_revision']=2
        result=self.plan(obs,[self.row()])
        self.assertEqual('end_history',result['operation']['operation'])
        self.assertEqual(2,result['operation']['expected_revision'])
    def test_corrections_manual_and_wrong_subject_held(self):
        for obs,row in [(self.observation(event='correction'),self.row()),
                        (self.observation(episode_id='history00000001'),self.row(is_manually_edited=True)),
                        (self.observation(episode_id='history00000001'),self.row(person='person000000002'))]:
            self.assertEqual('held',self.plan(obs,[row])['outcome'])
    def test_no_evidence_or_malformed_date_held(self):
        for obs in [self.observation(evidence=[]),self.observation(effective_date='not-a-date'),
                    self.observation(effective_date='2026-13'),self.observation(effective_date='2026-02-30'),
                    self.observation(event='missing_from_roster')]:
            self.assertEqual('held',self.plan(obs)['outcome'])
    def test_arrived_future_appointment_proposes_confirm_not_a_new_episode(self):
        row=self.row(appointment_status='future')
        result=self.plan(rows=[row])
        self.assertEqual('proposed',result['outcome'])
        op=result['operation']
        self.assertEqual('confirm_appointment',op['operation'])
        self.assertEqual('history00000001',op['target'])
        self.assertEqual(2,op['expected_revision'])
        self.assertEqual({'appointment_status':'current'},op['fields'])
    def test_still_future_appointment_stays_existing_not_confirmed(self):
        row=self.row(appointment_status='future',start_month=10,start_day=1)
        result=self.plan(self.observation(effective_date='2026-10-01'),[row])
        self.assertEqual('existing',result['outcome'])

    def test_exact_match_with_unknown_competing_episode_held(self):
        rows=[self.row(),self.row(id='history00000002',start_precision='unknown')]
        self.assertEqual('held',self.plan(rows=rows)['outcome'])
    def test_possible_promotion_is_not_assumed_concurrent(self):
        rows=[self.row(role_title='Manager')]
        self.assertEqual('held',self.plan(self.observation(effective_date='2026-09-15'),rows)['outcome'])
    def test_explicit_concurrent_evidence_creates_second_episode_without_ending_first(self):
        row=self.row(role_title='Manager');before=copy.deepcopy(row)
        obs=self.observation(effective_date='2026-09-15',concurrent=True)
        result=self.plan(obs,[row])
        self.assertEqual('proposed',result['outcome'])
        op=result['operation']
        self.assertEqual('create_history',op['operation'])
        self.assertEqual('true',op['fields']['concurrent'])
        self.assertEqual('Director',op['fields']['role_title'])
        self.assertEqual(before,row)
    def test_concurrent_evidence_still_holds_a_genuine_same_title_overlap(self):
        row=self.row()  # same 'Director' title and no end date
        obs=self.observation(effective_date='2026-09-15',concurrent=True)
        self.assertEqual('held',self.plan(obs,[row])['outcome'])
    def test_invalid_concurrent_flag_type_is_held(self):
        obs=self.observation(concurrent='yes')
        self.assertEqual('held',self.plan(obs)['outcome'])
    def test_baseline_is_independent_of_record_order(self):
        rows=[self.row(company='org000000000002'),self.row(id='history00000002',company='org000000000003')]
        self.assertEqual(self.plan(rows=rows)['baseline_fingerprint'],self.plan(rows=list(reversed(rows)))['baseline_fingerprint'])

    def test_correction_with_explicit_episode_proposes_update_history(self):
        obs=self.observation(event='correction',role_title='Chairman',episode_id='history00000001',expected_revision=2)
        result=self.plan(obs,[self.row()])
        self.assertEqual('proposed',result['outcome'])
        op=result['operation']
        self.assertEqual('update_history',op['operation'])
        self.assertEqual('history00000001',op['target'])
        self.assertEqual(2,op['expected_revision'])
        self.assertEqual({'role_title':'Chairman','role_title_raw':'Chairman','start_year':2026,
                           'start_month':9,'start_day':1,'start_precision':'day'},op['fields'])

    def test_correction_matching_stored_values_is_existing_not_proposed(self):
        obs=self.observation(event='correction',episode_id='history00000001',expected_revision=2)
        result=self.plan(obs,[self.row()])
        self.assertEqual('existing',result['outcome'])
        self.assertEqual('history00000001',result['episode_id'])

    def test_correction_colliding_with_another_episode_is_held(self):
        rows=[self.row(),self.row(id='history00000002',role_title='Chairman',
                                   start_year=2025,start_month=1,start_day=5)]
        obs=self.observation(event='correction',role_title='Chairman',effective_date='2025-01-05',
                              episode_id='history00000001',expected_revision=2)
        self.assertEqual('held',self.plan(obs,rows)['outcome'])

    def test_correction_of_manual_or_unknown_start_episode_held(self):
        obs=self.observation(event='correction',role_title='Chairman',episode_id='history00000001',expected_revision=2)
        self.assertEqual('held',self.plan(obs,[self.row(is_manually_edited=True)])['outcome'])
        unknown_start=self.row(start_precision='unknown',start_day=0,start_month=0,start_year=0)
        self.assertEqual('held',self.plan(obs,[unknown_start])['outcome'])


class PartialDateEpisodeMatchingTests(unittest.TestCase):
    """Year/month-precision observations and stored episodes: the source gets only as precise
    as the evidence actually is, and never a fabricated day."""
    def observation(self, **changes):
        value=dict(event='appointment',person=PERSON,company=COMPANY,role_title='Director',
                   effective_date='2026',episode_id='',evidence=[{'source':'source000000001',
                   'quote':'Jane appointed Director','quote_start':0,'quote_end':23}])
        value.update(changes)
        return value
    def row(self, **changes):
        value=dict(id='history00000001',person=PERSON,company=COMPANY,role_title='Director',
                   start_year=2020,start_month=0,start_day=0,start_precision='year',
                   appointment_status='current',revision=2,is_manually_edited=False)
        value.update(changes)
        return value
    def plan(self, observation=None, rows=None, as_of=date(2026,9,21)):
        return plan_history(observation or self.observation(), rows or [], as_of=as_of)

    def test_year_precision_creation_carries_no_fabricated_month_or_day(self):
        result=self.plan(self.observation(effective_date='2020'))
        fields=result['operation']['fields']
        self.assertEqual('proposed',result['outcome'])
        self.assertEqual(2020,fields['start_year'])
        self.assertEqual('year',fields['start_precision'])
        self.assertNotIn('start_month',fields)
        self.assertNotIn('start_day',fields)

    def test_month_precision_creation_omits_only_day(self):
        result=self.plan(self.observation(effective_date='2026-03'))
        fields=result['operation']['fields']
        self.assertEqual('proposed',result['outcome'])
        self.assertEqual((2026,3,'month'),(fields['start_year'],fields['start_month'],fields['start_precision']))
        self.assertNotIn('start_day',fields)

    def test_year_definitely_in_the_past_is_current_year_definitely_in_the_future_is_future(self):
        self.assertEqual('current',self.plan(self.observation(effective_date='2020'))['operation']['fields']['appointment_status'])
        self.assertEqual('future',self.plan(self.observation(effective_date='2027'))['operation']['fields']['appointment_status'])

    def test_review_reproduction_early_january_does_not_prematurely_confirm_the_whole_year(self):
        # Exact case from the history validation contract: effective_date='2026',
        # as_of=2026-01-02. Almost the entire year is still ahead of Jan 2, so this must hold,
        # not propose 'current'.
        result = self.plan(self.observation(effective_date='2026'), as_of=date(2026, 1, 2))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('appointment_status_uncertain_for_partial_date', result['reason'])

    def test_confirm_appointment_does_not_fire_on_a_straddling_future_episode(self):
        # A 'future' episode whose recorded year merely straddles as_of must not be silently
        # confirmed to 'current' - see existing()'s straddling guard. Matching start_year=2026
        # on the row so this exercises the exact-match -> existing() path, not the "different
        # dated same-title episode" ambiguity path.
        row = self.row(appointment_status='future', start_year=2026)
        result = self.plan(self.observation(effective_date='2026'), [row])
        self.assertEqual('held', result['outcome'])
        self.assertEqual('appointment_status_uncertain_for_partial_date', result['reason'])

    def test_confirm_appointment_still_fires_once_the_year_has_definitely_passed(self):
        row = self.row(appointment_status='future')
        result = self.plan(self.observation(effective_date='2020'), [row])
        self.assertEqual('proposed', result['outcome'])
        self.assertEqual('confirm_appointment', result['operation']['operation'])

    def test_departure_with_a_straddling_event_year_is_held_not_guessed(self):
        row = self.row(start_year=2020, start_precision='year')
        obs = self.observation(event='departure', effective_date='2026', episode_id='history00000001',
                                expected_revision=2)
        result = self.plan(obs, [row])
        self.assertEqual('held', result['outcome'])
        self.assertEqual('departure_date_uncertain_or_future', result['reason'])

    def test_year_straddling_as_of_is_uncertain_not_guessed_current(self):
        # as_of is 2026-09-21 (see plan()): the current year's remaining months (Oct-Dec) are
        # still ahead of as_of, so "sometime in 2026" cannot be safely called 'current' - this is
        # the exact bug an independent review caught (effective_date='2026', as_of=2026-01-02
        # would have proposed 'current' even though most of the year was still ahead).
        result = self.plan(self.observation(effective_date='2026'))
        self.assertEqual('held', result['outcome'])
        self.assertEqual('appointment_status_uncertain_for_partial_date', result['reason'])

    def test_exact_same_precision_match_reuses_existing_episode(self):
        result=self.plan(self.observation(effective_date='2020'),[self.row()])
        self.assertEqual('existing',result['outcome'])
        self.assertEqual('history00000001',result['episode_id'])

    def test_source_gets_more_precise_holds_for_explicit_correction_not_silent_overlap(self):
        # This is the regression that matters: a year-precision episode exists, and a LATER
        # scan of the same appointment finds a month-precision date for the same title. An
        # implicit appointment observation must not silently treat this as a duplicate/second
        # tenure (the misleading 'same_role_episode_overlap' outcome) - it holds with a reason
        # that tells the caller to resubmit as an explicit correction against this episode.
        result=self.plan(self.observation(effective_date='2020-03'),[self.row()])
        self.assertEqual('held',result['outcome'])
        self.assertEqual('episode_precision_mismatch_requires_correction',result['reason'])

    def test_explicit_correction_refines_a_year_precision_episode_to_month(self):
        obs=self.observation(event='correction',effective_date='2020-03',episode_id='history00000001',expected_revision=2)
        result=self.plan(obs,[self.row()])
        self.assertEqual('proposed',result['outcome'])
        op=result['operation']
        self.assertEqual('update_history',op['operation'])
        self.assertEqual((2020,3,'month'),(op['fields']['start_year'],op['fields']['start_month'],op['fields']['start_precision']))
        self.assertNotIn('start_day',op['fields'])

    def test_explicit_correction_further_refines_month_precision_episode_to_day(self):
        month_row=self.row(start_month=3,start_precision='month')
        obs=self.observation(event='correction',effective_date='2020-03-15',episode_id='history00000001',expected_revision=2)
        result=self.plan(obs,[month_row])
        self.assertEqual('proposed',result['outcome'])
        op=result['operation']
        self.assertEqual((2020,3,15,'day'),(op['fields']['start_year'],op['fields']['start_month'],
                                              op['fields']['start_day'],op['fields']['start_precision']))

    def test_departure_against_a_different_precision_start_is_uncertain_not_guessed(self):
        obs=self.observation(event='departure',effective_date='2026-09-15',
                              episode_id='history00000001',expected_revision=2)
        self.assertEqual('held',self.plan(obs,[self.row()])['outcome'])

    def test_estimated_year_and_unknown_precision_still_unmatched(self):
        for precision in ('estimated_year','unknown'):
            row=self.row(start_precision=precision)
            result=self.plan(self.observation(effective_date='2020'),[row])
            self.assertEqual('held',result['outcome'])

    def test_partial_precision_does_not_disturb_day_precision_regressions(self):
        # A day-precision observation against a day-precision episode still behaves exactly as
        # it always has - the generalisation must not blur exact-day matching.
        day_row=self.row(start_year=2026,start_month=9,start_day=1,start_precision='day')
        obs=self.observation(effective_date='2026-09-01')
        self.assertEqual('existing',self.plan(obs,[day_row])['outcome'])

    def test_malformed_partial_forms_are_held(self):
        for bad in ('2026-00','2026-13','2026-2','0000','20260901'):
            self.assertEqual('held',self.plan(self.observation(effective_date=bad))['outcome'])

class IntervalStatusSafetyTests(unittest.TestCase):
    observation = PartialDateEpisodeMatchingTests.observation
    row = PartialDateEpisodeMatchingTests.row
    plan = PartialDateEpisodeMatchingTests.plan
    def test_spanning_year_and_month_do_not_create_or_confirm(self):
        for effective,year,month,precision,as_of in [
            ('2026',2026,0,'year',date(2026,1,2)),
            ('2026-02',2026,2,'month',date(2026,2,1))]:
            for rows in ([],[self.row(start_year=year,start_month=month,start_precision=precision,appointment_status='future')]):
                result=self.plan(self.observation(effective_date=effective),rows,as_of=as_of)
                self.assertEqual('held',result['outcome'])
                self.assertEqual('appointment_status_uncertain_for_partial_date',result['reason'])
    def test_end_of_interval_can_confirm(self):
        row=self.row(start_year=2024,start_month=2,start_precision='month',appointment_status='future')
        result=self.plan(self.observation(effective_date='2024-02'),[row],as_of=date(2024,2,29))
        self.assertEqual('confirm_appointment',result['operation']['operation'])
    def test_departure_spanning_today_does_not_end_episode(self):
        row=self.row()
        obs=self.observation(event='departure',episode_id=row['id'],expected_revision=2,effective_date='2026')
        self.assertEqual('held',self.plan(obs,[row],as_of=date(2026,1,2))['outcome'])
    def test_correction_cannot_move_current_start_into_uncertain_interval(self):
        row=self.row()
        obs=self.observation(event='correction',episode_id=row['id'],expected_revision=2,effective_date='2026')
        self.assertEqual('held',self.plan(obs,[row],as_of=date(2026,1,2))['outcome'])
