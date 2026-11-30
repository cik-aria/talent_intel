import unittest
from talent_ingest.directory_adapters import pkns_subsidiaries,certified_adapters

URL='https://www.pkns.gov.my/en/subsidiaries/'
HTML='''<!doctype html><html><head><link rel="canonical" href="https://www.pkns.gov.my/en/subsidiaries/"></head><body><h3>Subsidiaries</h3><h4>Group of Companies</h4><h5 class="elementor-heading-title">EXAMPLE &amp; PARTNERS SDN BHD</h5><h6>Example Chief Executive Officer</h6><p>Website: <a href="https://example.org">Example</a></p><footer><h5>UNRELATED BERHAD</h5></footer></body></html>'''
ENDPOINT={'url':URL,'purpose':'cohort_list','authority_class':'primary','discovery_scope':'state_glc','adapter_version':'pkns-subsidiaries:v1'}

class DirectoryAdapterTests(unittest.TestCase):
 def test_exact_company_heading_and_no_invented_legal_fields(self):
  result=pkns_subsidiaries(ENDPOINT,{},HTML)
  self.assertFalse(result['complete']);self.assertEqual(len(result['rows']),1)
  row=result['rows'][0]
  self.assertEqual(row['name_raw'],'EXAMPLE & PARTNERS SDN BHD')
  self.assertEqual(row['context_relationship'],'subsidiary')
  self.assertEqual(row['registration_number'],'');self.assertEqual(row['jurisdiction'],'');self.assertEqual(row['effective_at'],'')
  self.assertEqual(HTML[row['quote_start']:row['quote_end']],row['quote'])
  self.assertNotIn('Chief Executive',row['quote'])
  self.assertEqual(row['identity_link']['url'],'https://example.org')
  link=row['identity_link'];self.assertEqual(HTML[link['quote_start']:link['quote_end']],link['quote'])
 def test_scope_url_and_layout_fail_closed(self):
  for patch in [{'url':'https://evil.example/en/subsidiaries/'},{'discovery_scope':'glc'},{'purpose':'board'},{'authority_class':'secondary'}]:
   with self.subTest(patch=patch),self.assertRaises(ValueError):pkns_subsidiaries({**ENDPOINT,**patch},{},HTML)
  for content in [HTML.replace('Group of Companies','Our Team'),HTML.replace('</footer>',''),HTML.replace('Subsidiaries</h3>','Former Subsidiaries</h3>'),HTML.replace('EXAMPLE &amp; PARTNERS SDN BHD','Our executive team'),HTML.replace('<h5 class=', '<h3 class='),HTML.replace('rel="canonical"','rel="alternate"')]:
   with self.subTest(content=content),self.assertRaises(ValueError):pkns_subsidiaries(ENDPOINT,{},content)
 def test_no_exit_from_missing_company_or_truncated_page(self):
  with self.assertRaises(ValueError):pkns_subsidiaries(ENDPOINT,{},HTML[:HTML.index('<footer>')])
  self.assertTrue(all(r['status']=='verified' for r in pkns_subsidiaries(ENDPOINT,{},HTML)['rows']))
 def test_runtime_registry_has_only_certified_family(self):
  self.assertEqual(set(certified_adapters()),{'pkns-subsidiaries:v1','mof-departments:v1'})

 def test_script_link_cannot_supply_identity_url(self):
  content=HTML.replace('<p>Website: <a href="https://example.org">Example</a></p>','<script>Website: <a href="https://evil.example">Fake</a></script>')
  self.assertIsNone(pkns_subsidiaries(ENDPOINT,{},content)['rows'][0]['identity_link'])

 def test_explicitly_hidden_directory_headings_are_rejected(self):
  variants=[
   HTML.replace('<h4>Group of Companies</h4>','<div hidden><h4>Group of Companies</h4></div>'),
   HTML.replace('<h5 class="elementor-heading-title">','<div aria-hidden="true"><h5 class="elementor-heading-title">').replace('</h5><h6>','</h5></div><h6>'),
   HTML.replace('<h5 class="elementor-heading-title">','<div style="display: none"><h5 class="elementor-heading-title">').replace('</h5><h6>','</h5></div><h6>'),
   HTML.replace('<h5 class="elementor-heading-title">','<div style="VISIBILITY : HIDDEN"><h5 class="elementor-heading-title">').replace('</h5><h6>','</h5></div><h6>'),
  ]
  for content in variants:
   with self.subTest(content=content),self.assertRaises(ValueError):pkns_subsidiaries(ENDPOINT,{},content)

 def test_hidden_company_cannot_reassign_its_visible_website_to_previous_company(self):
  hidden_company='<div hidden><h5 class="elementor-heading-title">HIDDEN HOLDINGS BERHAD</h5></div><p>Website: <a href="https://hidden.example">Hidden</a></p>'
  content=HTML.replace('<p>Website: <a href="https://example.org">Example</a></p>',hidden_company)
  with self.assertRaises(ValueError):pkns_subsidiaries(ENDPOINT,{},content)

 def test_explicitly_hidden_website_links_are_ignored(self):
  variants=[
   '<p>Website: <a hidden href="https://evil.example">Hidden</a></p>',
   '<p>Website: <a hidden href="https://evil.example">Hidden</a></p><p><a href="https://unrelated.example">Unrelated</a></p>',
   '<div aria-hidden="true"><p>Website: <a href="https://evil.example">Hidden</a></p></div>',
   '<div hidden>Website:</div><a href="https://unrelated.example">Unrelated</a>',
   '<div style="display:none"><p>Website: <a href="https://evil.example">Hidden</a></p></div>',
   '<div style="visibility: hidden"><p>Website: <a href="https://evil.example">Hidden</a></p></div>',
  ]
  for replacement in variants:
   content=HTML.replace('<p>Website: <a href="https://example.org">Example</a></p>',replacement)
   with self.subTest(replacement=replacement):
    self.assertIsNone(pkns_subsidiaries(ENDPOINT,{},content)['rows'][0]['identity_link'])
 def test_hidden_text_does_not_change_a_visible_company_name(self):
  content=HTML.replace('EXAMPLE &amp; PARTNERS SDN BHD','EXAMPLE <span hidden>OBSOLETE </span>&amp; PARTNERS SDN BHD')
  result=pkns_subsidiaries(ENDPOINT,{},content)
  row=result['rows'][0]
  self.assertEqual(row['name_raw'],'EXAMPLE & PARTNERS SDN BHD')
  self.assertEqual(content[row['quote_start']:row['quote_end']],row['quote'])