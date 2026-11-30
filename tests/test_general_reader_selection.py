import csv
import tempfile
import unittest
from pathlib import Path

from talent_ingest.general_reader import __main__ as reader

ROWS = [
    {'no': '1', 'company': 'Alpha', 'industry': 'x', 'category': 'x', 'type': 'Insurance', 'batch_name': 'a', 'org_id': 'ORG1'},
    {'no': '2', 'company': 'Beta', 'industry': 'x', 'category': 'x', 'type': 'Insurance', 'batch_name': 'b', 'org_id': 'ORG2'},
    {'no': '3', 'company': 'Gamma', 'industry': 'x', 'category': 'x', 'type': 'Unlisted', 'batch_name': 'c', 'org_id': 'ORG3'},
    {'no': '4', 'company': 'Alpha again', 'industry': 'x', 'category': 'x', 'type': 'Insurance', 'batch_name': 'a2', 'org_id': 'ORG1'},
]


class CompanySelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = Path(self.tmp.name) / 'config'
        config.mkdir()
        with open(config / 'companies.csv', 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(ROWS[0]))
            writer.writeheader()
            writer.writerows(ROWS)

    def ids(self, **kwargs):
        return [r['org_id'] for r in reader._companies(self.tmp.name, **kwargs)]

    def test_type_selection_is_unchanged_and_deduplicated(self):
        self.assertEqual(self.ids(company_type='Insurance'), ['ORG1', 'ORG2'])

    def test_named_organisations_only(self):
        self.assertEqual(self.ids(org_ids=['ORG3', 'ORG1']), ['ORG1', 'ORG3'])

    def test_repeated_organisation_is_read_once(self):
        self.assertEqual(self.ids(org_ids=['ORG1', 'ORG1']), ['ORG1'])

    def test_unknown_organisation_stops_the_run(self):
        with self.assertRaises(SystemExit) as caught:
            self.ids(org_ids=['ORG1', 'ORG999'])
        self.assertIn('ORG999', str(caught.exception))

    def test_type_and_org_together_or_neither_is_refused(self):
        for argv in (['run', '--out', 'x', '--main', 'y'],
                     ['run', '--type', 'Insurance', '--org', 'ORG1', '--out', 'x', '--main', 'y']):
            with self.assertRaises(SystemExit):
                reader.main(argv)


if __name__ == '__main__':
    unittest.main()
