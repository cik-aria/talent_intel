import unittest
from unittest.mock import patch
from talent_ingest.planner import plan_roster

class RosterPlannerTests(unittest.TestCase):
 def plan(self,value):
  self.org={'id':'company00000001','org_id':'ORG_TEST','name':'Example','website':'https://example.org','leadership_url':value}
  with patch('talent_ingest.planner.load_snapshot',return_value={'collections':{'organisations':[self.org]}}):
   return plan_roster('.', 'ORG_TEST')
 def test_compound_and_newline_sources_preserve_order_and_raw_field(self):
  value='https://example.org/board | https://example.org/management\nhttps://example.org/board'
  result=self.plan(value)
  self.assertEqual(result['registered_urls'],['https://example.org/board','https://example.org/management'])
  self.assertEqual(self.org['leadership_url'],value)
  self.assertFalse(result['paid_calls'])
 def test_encoded_pipe_is_not_split(self):
  url='https://example.org/team?q=board%7Cmanagement'
  self.assertEqual(self.plan(url)['registered_urls'],[url])
 def test_invalid_component_is_not_silently_dropped(self):
  for value in ['https://example.org/board | javascript:bad','https://example.org/board | https://example.org/bad path','https://example.org/board | ','| https://example.org/board','https://example.org/board||https://example.org/management']:
   with self.subTest(value=value),self.assertRaises(ValueError):self.plan(value)
