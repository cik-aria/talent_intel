import unittest
from datetime import datetime,timezone

TEXT='| Company | Registration | Jurisdiction | Status | Effective | Website |\n|---|---|---|---|---|---|\n| NewCo Limited | 123 | MY | verified | 2026-09-01T00:00:00Z | https://example.org/newco |\n'
class DiscoveryTests(unittest.TestCase):
 def test_table_keeps_exact_evidence_and_legal_identity(self):
  from talent_ingest.company_discovery import parse_directory
  rows=parse_directory(TEXT,'glc')
  self.assertEqual(len(rows),1);row=rows[0]
  self.assertEqual(row['registration_number'],'123');self.assertEqual(TEXT[row['quote_start']:row['quote_end']],row['quote'])
 def test_unrecognised_layout_does_not_invent_membership(self):
  from talent_ingest.company_discovery import parse_directory
  with self.assertRaises(ValueError):parse_directory('A paragraph about a company','glc')
 def test_absence_partial_exit_and_duplicate_are_safe(self):
  from talent_ingest.company_discovery import validate_directory
  from talent_ingest.company_discovery import parse_directory
  rows=parse_directory(TEXT,'glc')
  self.assertEqual(len(validate_directory({'rows':rows+rows,'complete':True},'glc')['rows']),1)
  ended={**rows[0],'status':'ended'}
  result=validate_directory({'rows':[ended],'complete':False},'glc')
  self.assertFalse(result['rows']);self.assertEqual(len(result['held']),1)
  self.assertEqual(validate_directory({'rows':[],'complete':False},'glc')['rows'],[])

if __name__=='__main__':unittest.main()
