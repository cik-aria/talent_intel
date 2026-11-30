import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from normalize_manual_rosters import count_dates, normalise_name, parse_date, split_source


class SplitSource(unittest.TestCase):
    def test_bare_url_keeps_no_note(self):
        self.assertEqual(split_source('https://www.mara.gov.my/en/mara-management-team/'),
                         ('https://www.mara.gov.my/en/mara-management-team/', ''))

    def test_document_url_may_contain_spaces(self):
        url, note = split_source(
            'https://www.keyasic.com/images/2025/Key ASIC Berhad - Annual Report 2025.pdf '
            '(pages 3-8, Board of Directors)')
        self.assertEqual(url, 'https://www.keyasic.com/images/2025/Key ASIC Berhad - Annual Report 2025.pdf')
        self.assertEqual(note, 'pages 3-8, Board of Directors')

    def test_query_string_after_extension_is_kept(self):
        url, note = split_source('https://x.my/a.pdf?page=3 (notes)')
        self.assertEqual(url, 'https://x.my/a.pdf?page=3')
        self.assertEqual(note, 'notes')

    def test_parenthetical_annotation_is_separated(self):
        self.assertEqual(split_source('http://vinvest.com.my/ (About Us > Board of Directors)'),
                         ('http://vinvest.com.my/', 'About Us > Board of Directors'))

    def test_non_url_is_all_note(self):
        self.assertEqual(split_source('no official page found'), ('', 'no official page found'))


class ParseDate(unittest.TestCase):
    def test_full_date(self):
        self.assertEqual(parse_date('12 November 2022'), ('2022-11-12', 'day'))

    def test_month_only_never_invents_a_day(self):
        self.assertEqual(parse_date('March 2022'), ('2022-03', 'month'))

    def test_first_date_wins_when_several_events_are_described(self):
        self.assertEqual(
            parse_date('15 June 2006 (appointed to Board); redesignated Chief Executive Officer 30 October 2014'),
            ('2006-06-15', 'day'))

    def test_empty_stays_empty(self):
        self.assertEqual(parse_date(''), ('', ''))

    def test_unparseable_text_yields_nothing(self):
        self.assertEqual(parse_date('since incorporation'), ('', ''))

    def test_impossible_day_falls_back_rather_than_fabricating(self):
        self.assertEqual(parse_date('45 June 2006'), ('2006-06', 'month'))


class CountDates(unittest.TestCase):
    def test_month_year_inside_a_full_date_is_not_a_second_date(self):
        self.assertEqual(count_dates('12 November 2022'), 1)

    def test_two_distinct_events_are_counted(self):
        self.assertEqual(count_dates('24 June 2014; re-appointed 25 September 2020'), 2)

    def test_no_date(self):
        self.assertEqual(count_dates(''), 0)


class NormaliseName(unittest.TestCase):
    def test_curly_apostrophe_folds_to_ascii(self):
        self.assertEqual(normalise_name('Dato’ Seri Zulfikri'), "Dato' Seri Zulfikri")

    def test_whitespace_collapses(self):
        self.assertEqual(normalise_name('  Loi   Tuan  Ee '), 'Loi Tuan Ee')


if __name__ == '__main__':
    unittest.main()
