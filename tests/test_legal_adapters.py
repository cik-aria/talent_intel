import unittest,json
from talent_ingest.legal_adapters import pecb_identity,certified_identity_adapters
URL='https://pecb.com.my/'
FINAL='https://www.pecbproperties.com.my/'
ENDPOINT={'url':URL,'purpose':'company_identity','authority_class':'primary','adapter_version':'pecb-legal:v1'}
BODY='<html><body><p>Property developer in Malaysia.</p><footer id="pecb-footer-final"><p>PECB Properties Berhad. Reg 198101002022 (0068135-P). All Rights Reserved.</p></footer></body></html>'
def envelope(body=BODY,**changes):
 return json.dumps({'request_url':URL,'final_url':FINAL,'status':200,'redirects':[{'url':URL,'status':301,'location':FINAL}],'html':body,**changes},ensure_ascii=False)
class LegalAdapterTests(unittest.TestCase):
 def test_exact_published_identifier_and_quote(self):
  content=envelope();r=pecb_identity(ENDPOINT,{},content)
  self.assertEqual(r['registration_number'],'198101002022');self.assertEqual(r['name_raw'],'PECB Properties Berhad');self.assertEqual(r['jurisdiction'],'MY')
  self.assertEqual(content[r['quote_start']:r['quote_end']],r['quote'])
 def test_unregistered_redirect_and_failure_rejected(self):
  for change in [{'final_url':'https://evil.example/'},{'redirects':[]},{'status':403},{'redirects':[{'url':URL,'status':301,'location':'https://evil.example/'}]}]:
   with self.subTest(change=change),self.assertRaises(ValueError):pecb_identity(ENDPOINT,{},envelope(**change))
 def test_hidden_missing_duplicate_and_wrong_footer_rejected(self):
  for body in [BODY.replace('pecb-footer-final','other-footer'),BODY.replace('198101002022','123'),BODY.replace('<p>PECB','<script>PECB').replace('Reserved.</p>','Reserved.</script>'),BODY.replace('</footer>','<p>PECB Properties Berhad. Reg 198101002023 (0068135-P). All Rights Reserved.</p></footer>')]:
   with self.subTest(body=body),self.assertRaises(ValueError):pecb_identity(ENDPOINT,{},envelope(body))
 def test_unknown_family_not_enabled(self):self.assertEqual(set(certified_identity_adapters()),{'pecb-legal:v1','selgate-legal:v1'})

 def test_hidden_or_negated_registration_is_not_evidence(self):
  for body in [BODY.replace('<footer id=', '<footer hidden id='),BODY.replace('<body>','<body aria-hidden="true">'),BODY.replace('<footer id=', '<footer style="display: none" id='),BODY.replace('<p>PECB','<p style="visibility:hidden">PECB'),BODY.replace('<p>PECB','<p>Obsolete: PECB')]:
   with self.subTest(body=body),self.assertRaises(ValueError):pecb_identity(ENDPOINT,{},envelope(body))
