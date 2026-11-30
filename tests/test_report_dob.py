"""Verified explicit birth dates must reach derived report age calculations."""
import copy
from datetime import date, datetime, timezone
import unittest
from unittest.mock import patch

from talent_ingest import pocketbase as pb


class ReportBirthDateTests(unittest.TestCase):
    def snapshot(self, **fields):
        person = {'id': 'person1', 'slug': 'person-one', 'full_name': 'Synthetic Person',
                  'estimated_age': 50, 'age_valid_year': 2020, 'age_printed': 49,
                  'age_source_year': 2019, 'date_of_birth': '1973-06-25',
                  'date_of_birth_evidence': {'fact': {'source_url': 'https://official.example/bio',
                                                   'verification': {'input_sha256': 'receipt'}}},
                  **fields}
        collections = {'people': [person], 'organisations': [], 'deletions': []}
        return {'collections': collections, 'sha256': 'immutable-snapshot',
                'source_url': 'https://pb.example', 'fetched_at': '2026-10-31T00:00:00Z'}

    def test_explicit_dob_replaces_outdated_report_age_and_prevents_double_forwarding(self):
        result = pb.report_data(self.snapshot(), as_of=date(2026, 10, 31))
        person = result['people'][0]
        self.assertEqual(person['estimated_age'], 53)
        self.assertEqual(person['age_valid_year'], 2026)
        self.assertEqual(result['stats']['avg_age'], 53)
        from scripts import build_succession
        with patch.object(build_succession, 'date') as clock:
            clock.today.return_value = date(2026, 10, 31)
            self.assertEqual(build_succession.current_age(person), 53)

    def test_completed_age_respects_birthday_boundaries(self):
        for day, expected in [(date(2026, 6, 24), 52), (date(2026, 6, 25), 53),
                              (date(2026, 6, 26), 53)]:
            with self.subTest(day=day):
                self.assertEqual(pb.report_data(self.snapshot(), as_of=day)['people'][0]['estimated_age'], expected)

    def test_leap_day_uses_completed_calendar_age(self):
        for day, expected in [(date(2025, 2, 28), 24), (date(2025, 3, 1), 25),
                              (date(2024, 2, 29), 24)]:
            with self.subTest(day=day):
                result = pb.report_data(self.snapshot(date_of_birth='2000-02-29'), as_of=day)
                self.assertEqual(result['people'][0]['estimated_age'], expected)

    def test_missing_partial_invalid_or_future_dob_keeps_legacy_age_unchanged(self):
        for value in [None, '', 1973, {}, '1973', '1973-06', '19730625', '1973-6-25',
                      '25 June 1973', '1900-02-29', '2026-02-30', '2027-01-01']:
            with self.subTest(value=value):
                result = pb.report_data(self.snapshot(date_of_birth=value), as_of=date(2026, 10, 31))
                person = result['people'][0]
                self.assertEqual(person['estimated_age'], 50)
                self.assertEqual(person['age_valid_year'], 2020)

    def test_no_dob_behavior_and_existing_projection_fields_are_preserved(self):
        source = self.snapshot()
        del source['collections']['people'][0]['date_of_birth']
        projected = pb.report_data(source, as_of=date(2026, 10, 31))['people'][0]
        self.assertEqual(projected, {**source['collections']['people'][0], '_pid': 'person-one'})

    def test_projection_preserves_snapshot_and_source_receipt_provenance(self):
        source = self.snapshot()
        original = copy.deepcopy(source)
        report = pb.report_data(source, as_of=date(2026, 10, 31))
        self.assertEqual(source, original)
        self.assertEqual(report['people'][0]['date_of_birth_evidence'],
                         original['collections']['people'][0]['date_of_birth_evidence'])
        self.assertEqual(report['people'][0]['age_printed'], 49)
        self.assertEqual(report['people'][0]['age_source_year'], 2019)
        self.assertEqual(report['_cache']['records_sha256'], pb.checksum(original['collections']))
        self.assertEqual(report['_cache']['snapshot_sha256'], 'immutable-snapshot')
        self.assertEqual(report['_cache']['people_sha256'], pb.checksum(report['people']))

    def test_default_date_uses_malaysia_day_at_utc_year_boundary(self):
        instant = datetime(2025, 12, 31, 16, 30, tzinfo=timezone.utc)
        with patch.object(pb, 'datetime') as clock:
            clock.now.side_effect = lambda zone: instant.astimezone(zone)
            report = pb.report_data(self.snapshot(date_of_birth='1973-01-01'))
        self.assertEqual(report['people'][0]['estimated_age'], 53)
        self.assertEqual(report['people'][0]['age_valid_year'], 2026)


if __name__ == '__main__':
    unittest.main()
