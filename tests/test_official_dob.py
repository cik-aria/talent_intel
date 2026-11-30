"""Explicit birth dates require source review and a bound Jev pass."""
import copy
import unittest
from unittest.mock import Mock

from jev_fixtures import evaluator
from talent_ingest import official_dob as dob


class DobTests(unittest.TestCase):
    def setUp(self):
        self.person = {'person_id': 'p1', 'full_name': 'Jane Tan'}
        self.live = {'id': 'p1', 'full_name': 'Jane Tan', 'updated': 'now'}
        self.fact = {'value': '1963-03-15', 'source_url': 'https://rmp2u.rmp.gov.my/bio',
                     'source_sha256': 'a' * 64, 'quote': 'Jane Tan dilahirkan pada 15 Mac 1963.',
                     'identity_review': 'Matched name and career to p1.',
                     'official_source_review': 'Official government biography.', 'conflicts': []}
        self.score()

    def score(self, score=.95):
        self.fact['verification'] = evaluator(score).evaluate(
            self.person, 'date_of_birth', self.fact, self.fact['quote'])

    def test_complete_dates_english_malay_and_iso(self):
        for quote in ['Born on March 15, 1963.', 'Tarikh Lahir: 15 Mac 1963',
                      'Date of Birth: 1963-03-15']:
            self.assertTrue(dob.explicit_date('1963-03-15', quote), quote)

    def test_ordinal_birth_dates_preserve_exact_scored_quote(self):
        for day, printed in [(1, '1st'), (2, '2nd'), (3, '3rd'), (11, '11th'),
                             (12, '12th'), (13, '13th'), (21, '21st'), (22, '22nd'),
                             (23, '23rd'), (26, '26th')]:
            for date_text in (f'{printed} April 1977', f'April {printed}, 1977'):
                with self.subTest(date_text=date_text):
                    self.fact.update(value=f'1977-04-{day:02d}',
                                     quote=f'Jane Tan (born on {date_text}) is the chair.')
                    self.score()
                    self.assertTrue(dob.explicit_date(self.fact['value'], self.fact['quote']))
                    fields = dob.fields_for(self.live, self.person, self.fact)
                    self.assertEqual(fields['date_of_birth'], self.fact['value'])
                    self.assertEqual(fields['date_of_birth_evidence']['fact']['quote'], self.fact['quote'])

    def test_incorrect_ordinal_or_appointment_date_is_not_a_birth_date(self):
        for value, quote in [('1977-04-26', 'Born on 26st April 1977.'),
                             ('1977-04-21', 'Born on 21th April 1977.'),
                             ('1977-04-11', 'Born on April 11st, 1977.'),
                             ('1977-04-26', 'Appointed on 26th April 1977.'),
                             ('1977-04-26', 'Born in Kuala Lumpur. Appointed on 26th April 1977.')]:
            self.assertFalse(dob.explicit_date(value, quote), quote)

    def test_partial_invalid_ambiguous_and_event_dates_rejected(self):
        for value, quote in [('1963-03', 'Born March 1963'), ('1963-02-30', 'Born 30 February 1963'),
                             ('1963-03-15', 'Born 15/03/1963'), ('1963-03-15', 'Appointed 15 March 1963'),
                             ('1963-03-15', 'Born in Penang. Appointed 15 March 1963'),
                             ('1963-03-15', 'Age 63 in 2026'), ('2999-03-15', 'Born 15 March 2999')]:
            self.assertFalse(dob.explicit_date(value, quote), quote)

    def test_atomic_date_and_evidence(self):
        fields = dob.fields_for(self.live, self.person, self.fact)
        self.assertEqual(set(fields), {'date_of_birth', 'date_of_birth_evidence'})
        self.assertEqual(fields['date_of_birth_evidence']['fact'], self.fact)

    def test_low_missing_stale_receipts_rejected(self):
        for mode in ['low', 'missing', 'stale']:
            self.score(.2 if mode == 'low' else .95)
            if mode == 'missing': self.fact.pop('verification')
            if mode == 'stale': self.fact['identity_review'] = 'Changed review'
            with self.assertRaises(ValueError): dob.fields_for(self.live, self.person, self.fact)

    def test_manual_merged_conflicting_or_different_identity_held(self):
        for changes in [{'is_manually_edited': True}, {'merged_into': 'p2'},
                        {'date_of_birth': '1963-03-16'}, {'id': 'p2'}, {'full_name': 'Other Person'}]:
            with self.assertRaises(ValueError):
                dob.fields_for({**self.live, **changes}, self.person, self.fact)

    def test_source_conflicts_or_unreviewed_evidence_held_even_with_jev_pass(self):
        original = copy.deepcopy(self.fact)
        for changes in [{'conflicts': ['Another source disagrees']}, {'identity_review': ''},
                        {'official_source_review': ''}, {'source_sha256': ''}]:
            self.fact = {**original, **changes}; self.score()
            with self.assertRaises(ValueError): dob.fields_for(self.live, self.person, self.fact)

    def test_same_date_is_noop(self):
        self.assertEqual(dob.fields_for({**self.live, 'date_of_birth': self.fact['value']},
                                       self.person, self.fact), {})

    def test_apply_reads_live_record_and_writes_with_cas(self):
        writer = Mock(); writer.get.return_value = self.live
        dob.apply(writer, self.person, self.fact)
        args = writer.update.call_args.args
        self.assertEqual(args[:2], ('people', 'p1'))
        self.assertEqual(args[3], self.live)
        writer.get.assert_called_once_with('people', 'p1')

    def test_schema_existing_wrong_type_fails_without_mutation(self):
        writer = Mock(); writer.call.return_value = {'schema': [{'name': 'date_of_birth', 'type': 'number'}]}
        with self.assertRaises(ValueError): dob.ensure_fields(writer)
        writer.call.assert_called_once_with('GET', '/api/collections/people')

    def test_flagged_apply_never_writes(self):
        self.score(.3)
        writer = Mock(); writer.get.return_value = self.live
        with self.assertRaises(ValueError): dob.apply(writer, self.person, self.fact)
        writer.update.assert_not_called()

    def test_quote_must_be_in_scored_context(self):
        self.fact['verification'] = evaluator().evaluate(
            self.person, 'date_of_birth', self.fact, 'Another person was born in March.')
        with self.assertRaisesRegex(ValueError, 'quote_missing'):
            dob.fields_for(self.live, self.person, self.fact)

    def test_existing_schema_is_noop(self):
        writer = Mock(); writer.call.return_value = {'schema': [
            {'name': 'date_of_birth', 'type': 'text'},
            {'name': 'date_of_birth_evidence', 'type': 'json'}]}
        dob.ensure_fields(writer)
        writer.call.assert_called_once_with('GET', '/api/collections/people')


if __name__ == '__main__':
    unittest.main()
