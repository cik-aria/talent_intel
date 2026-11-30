"""Bursa replay and verification tests; synthetic unless explicitly labelled captured."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from talent_ingest import bursa
from scripts import verify_enrichment as ve
from jev_fixtures import evaluator

COMPANY = {'org_id': 'ORG1', 'stock_code': '5250', 'company': '7-ELEVEN MALAYSIA HOLDINGS BERHAD'}
DETAIL = bursa.SEARCH_URL + '/announcement_details?ann_id=12345'
SOURCE = 'https://disclosure.bursamalaysia.com/FileAccess/viewHtml?e=12345'
PDF = 'https://disclosure.bursamalaysia.com/FileAccess/apbursaweb/download?id=123&name=EA_DS_ATTACHMENTS'


def filing(change='Appointment', designation='Chief Executive Officer', extra=''):
    fields = {'Company Name': COMPANY['company'], 'Date Announced': '30 Oct 2026',
              'Category': 'Change in Chief Executive Officer', 'Reference Number': 'C04-123',
              'Date of change': '01 Nov 2026', 'Name': 'MS JANE TAN',
              'Type of change': change, 'Designation': designation}
    return '<h3>Change in Chief Executive Officer</h3><table>' + ''.join(
        f'<tr><td>{k}</td><td>{v}</td></tr>' for k, v in fields.items()) + '</table>' + extra


def listing(**kw):
    return dict({'announcement_id': '12345', 'url': DETAIL, 'company': COMPANY['company'],
                 'stock_code': '5250', 'announcement_date': '2026-10-30',
                 'title': 'Change in Chief Executive Officer'}, **kw)


def search_html(rows=1, code='5250', info='Showing 1 to 1 of 1 entries'):
    return '<table id="table-announcements"><tbody>' + (f'<tr><td>1</td><td>30 Oct 2026</td>'
        f'<td><a href="/trade/trading_resources/listing_directory/company-profile?stock_code={code}">'
        f'{COMPANY["company"]}</a></td><td><a href="{DETAIL}">Change in Chief Executive Officer</a>'
        '</td></tr>') * rows + f'</tbody></table><div id="table-announcements_info">{info}</div>'


class ParsingTests(unittest.TestCase):
    def test_madam_is_only_removed_as_a_leading_standalone_honorific(self):
        for name in ('MADAM JANE TAN', 'Madam. Jane Tan', 'madam Jane Tan'):
            self.assertEqual(bursa.person_name(name), bursa.person_name('Jane Tan'))
        for name in ('Madame Jane Tan', 'MadamJane Tan', 'Jane Madam Tan'):
            self.assertNotEqual(bursa.person_name(name), bursa.person_name('Jane Tan'))

    def test_captured_search_with_matching_responsive_dates(self):
        html=(Path(__file__).parent/'fixtures/bursa/search_5250_20261030.html').read_text(encoding='utf-8')
        result=bursa.parse_search(html,COMPANY,'2026-10-30','2026-10-30')
        self.assertEqual(result['rows'][0]['announcement_id'],'3721057')
        with self.assertRaises(ValueError):
            bursa.parse_search(html.replace('30 Oct<br>2026','29 Oct<br>2026'),COMPANY,'2026-10-01','2026-10-31')

    def test_search_binds_company_stock_and_date_window(self):
        result = bursa.parse_search(search_html(), COMPANY, '2026-10-01', '2026-10-31')
        self.assertEqual(result['rows'], [listing()])
        self.assertEqual(result['total'], 1)
        for html, start in [(search_html(code='9999'), '2026-10-01'), (search_html(), '2026-10-31'),
                            (search_html().replace(COMPANY['company'], 'OTHER BERHAD'), '2026-10-01')]:
            with self.assertRaises(ValueError):
                bursa.parse_search(html, COMPANY, start, '2026-10-31')

    def test_loading_truncated_and_duplicate_rows_are_not_empty_success(self):
        for html in ['Loading...', search_html(info='Showing 1 to 2 of 2 entries'), search_html(rows=2)]:
            with self.subTest(html=html), self.assertRaises(ValueError):
                bursa.parse_search(html, COMPANY, '2026-10-01', '2026-10-31')
        empty = search_html(rows=0, info='Showing 0 to 0 of 0 entries')
        self.assertEqual(bursa.parse_search(empty, COMPANY, '2026-10-01', '2026-10-31')['rows'], [])

    def test_appointment_and_resignation_keep_effective_date_separate(self):
        for kind in ['Appointment', 'Resignation']:
            event = bursa.parse_filing(filing(kind), listing())['event']
            self.assertEqual(event['event_type'], kind.lower())
            self.assertEqual(event['effective_date'], '2026-11-01')
            self.assertEqual(event['announcement_date'], '2026-10-30')
            self.assertFalse(event['load_eligible'])

    def test_ambiguous_roles_amendments_and_unsupported_changes_are_held(self):
        for html in [filing(designation='Others'), filing('Redesignation'),
                     filing(extra='<p>This is an amended announcement.</p>'),
                     filing().replace('01 Nov 2026', 'Not stated'),
                     filing(extra='<table><tr><td>Name</td><td>OTHER PERSON</td></tr></table>')]:
            with self.subTest(html=html):
                self.assertIsNone(bursa.parse_filing(html, listing())['event'])

    def test_captured_principal_officer_resignation_is_held_for_other_designation(self):
        html = (Path(__file__).parent/'fixtures/bursa/principal_officer_3721057.html').read_text(encoding='utf-8')
        result = bursa.parse_filing(html, listing(title='Change in Principal Officer'))
        self.assertIsNone(result['event'])
        self.assertIn('designation', result['reason'])

    def test_iframe_must_be_official_and_match_announcement(self):
        self.assertEqual(bursa.disclosure_url(f'<iframe src="{SOURCE}#outer"></iframe>', '12345'), SOURCE)
        for url in [SOURCE.replace('12345','54321'), 'https://evil.test/?e=12345',
                    'https://disclosure.bursamalaysia.com.evil.test/FileAccess/viewHtml?e=12345']:
            with self.assertRaises(ValueError):
                bursa.disclosure_url(f'<iframe src="{url}"></iframe>', '12345')

    def test_report_attachment_keeps_label_and_does_not_infer_annual_pdf(self):
        html = '<h3>Annual Report &amp; CG Report</h3><table>' + ''.join(
            f'<tr><td>{k}</td><td>{v}</td></tr>' for k,v in {
                'Company Name': COMPANY['company'], 'Date Announced':'30 Oct 2026',
                'Annual Report for Financial Year Ended':'30 Jun 2026'}.items()) + '</table>'
        result = bursa.parse_filing(html + f'<a href="{PDF}">CG Report.pdf</a>', listing(title='Annual Report & CG Report - 2026'))
        self.assertEqual(result['attachments'], [{'url': PDF, 'label':'CG Report.pdf'}])
        self.assertEqual(result['financial_year_end'], '2026-06-30')
        self.assertIsNone(result['event'])


class StoreAndVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = bursa.EvidenceStore(self.root/'bursa')
        self.path = self.store.save(COMPANY, listing(), SOURCE, filing(), [], [])
        self.evaluator = evaluator()

    def test_event_round_trip_uses_existing_verified_jsonl_contract(self):
        candidate = self.store.candidate(self.path)
        path = self.root/'candidates.jsonl'
        path.write_text(json.dumps(candidate)+'\n', encoding='utf-8')
        totals, _, target = ve.verify(path, ve.Sources(bursa_store=self.root/'bursa'), self.evaluator)
        self.assertEqual(totals, {'facts':1,'verified':1})
        checked = json.loads(target.read_text())['checks'][0]
        self.assertEqual(checked['field'], 'appointment')
        self.assertEqual(checked['fact']['effective_date'], '2026-11-01')

    def test_madam_source_name_matches_bare_canonical_identity(self):
        source = filing().replace('MS JANE TAN', 'MADAM JANE TAN')
        path = self.store.save(COMPANY, listing(), SOURCE, source, [], [])
        row = {**self.store.candidate(path), 'full_name': 'Jane Tan'}
        self.assertTrue(self.check(row)['verified'])

    def test_forged_event_wrong_identity_or_company_does_not_verify(self):
        base = self.store.candidate(self.path)
        for field, value in [('full_name','JOHN OTHER'), ('stock_code','9999'), ('org_id','ORG2')]:
            row = {**base, field:value}
            self.assertFalse(self.check(row)['verified'])
        row = copy.deepcopy(base)
        row['facts']['appointment']['effective_date'] = '2020-01-01'
        self.assertFalse(self.check(row)['verified'])

    def test_appointment_date_cannot_use_announcement_or_resignation_date(self):
        base = self.store.candidate(self.path)
        source_fact = base['facts']['appointment']
        row = {**base, 'facts':{'date_of_appointment':{**source_fact,'value':'2026-10-30'}}}
        self.assertFalse(self.check(row)['verified'])
        row['facts']['date_of_appointment']['value'] = '2026-11-01'
        self.assertTrue(self.check(row)['verified'])
        path = self.store.save(COMPANY,listing(),SOURCE,filing('Resignation'),[],[])
        source_fact = self.store.candidate(path)['facts']['resignation']
        row['facts']['date_of_appointment'] = {**source_fact,'value':'2026-11-01'}
        self.assertFalse(self.check(row)['verified'])

    def check(self, row):
        path = self.root/'facts.jsonl'; path.write_text(json.dumps(row), encoding='utf-8')
        _, _, target = ve.verify(path, ve.Sources(bursa_store=self.root/'bursa'), self.evaluator)
        return json.loads(target.read_text())['checks'][0]

    def test_bursa_requires_explicit_saved_evidence_and_other_bans_remain(self):
        self.assertIsNone(ve.Sources().text(SOURCE)[0])
        self.assertTrue(ve.not_allowed('linkedin.com'))
        with patch.object(ve.access, '_get', side_effect=AssertionError('no HTTP')):
            self.assertIsNone(ve.Sources(bursa_store=self.root/'bursa').text(SOURCE+'0')[0])

    def test_tampered_blob_and_manifest_are_rejected_on_resume(self):
        manifest = self.store.load(self.path)
        blob = self.root/'bursa'/'blobs'/manifest['html_sha256']
        blob.write_text('corrupted')
        with self.assertRaises(ValueError): self.store.load(self.path)
        with self.assertRaises(ValueError): self.store.complete(listing(), COMPANY)

    def test_newer_partial_capture_does_not_resume_older_complete_filing(self):
        self.store.save(COMPANY,listing(),SOURCE,filing(),[],[{'error':'incomplete refresh'}])
        self.assertIsNone(self.store.complete(listing(),COMPANY))

    def test_manifest_tampering_is_rejected(self):
        self.path.write_text(self.path.read_text().replace('ORG1','ORG2'))
        with self.assertRaisesRegex(ValueError,'manifest hash'): self.store.load(self.path)

    def test_report_fact_is_bound_to_person_company_and_pdf_page(self):
        attachment = self.store.attachment(PDF, 'Annual Report.pdf', b'%PDF-fake',
                                           ['Company Overview', 'JANE TAN is Malaysian.'])
        report_html = filing().replace('Change in Chief Executive Officer','Annual Report & CG Report') + f'<a href="{PDF}">Annual Report.pdf</a>'
        self.store.save(COMPANY, listing(title='Annual Report & CG Report'), SOURCE, report_html, [attachment], [])
        row = {**COMPANY,'full_name':'Jane Tan','facts':{'nationality':{
            'value':'Malaysian','source_url':PDF,'page':2,'quote':'JANE TAN is Malaysian.'}}}
        self.assertTrue(self.check(row)['verified'])
        row['facts']['nationality']['page'] = 1
        self.assertFalse(self.check(row)['verified'])
        row['facts']['nationality']['page'] = 2
        row['full_name'] = 'John Other'
        self.assertFalse(self.check(row)['verified'])

    def test_failed_report_refresh_cannot_verify_from_old_pdf_without_explicit_version(self):
        attachment=self.store.attachment(PDF,'Annual Report.pdf',b'%PDF-test',['JANE TAN is Malaysian.'])
        html=filing()+f'<a href="{PDF}">Annual Report.pdf</a>'
        old=self.store.save(COMPANY,listing(),SOURCE,html,[attachment],[])
        self.store.save(COMPANY,listing(),SOURCE,html,[],[{'url':PDF,'error':'download failed'}])
        with self.assertRaisesRegex(ValueError,'latest capture'): self.store.source(PDF)
        self.assertEqual(self.store.source(PDF,manifest=str(old))[2],['JANE TAN is Malaysian.'])


class CaptureTests(unittest.TestCase):
    def test_report_download_text_and_missing_attachment_are_recorded(self):
        report_html = filing().replace('Change in Chief Executive Officer','Annual Report & CG Report') + f'<a href="{PDF}">Annual Report.pdf</a>'
        class Browser:
            fail = False
            def search(self, company, start, end, category, max_pages):
                return ([listing(title='Annual Report & CG Report')] if category == 'AR,ARCO' else []),[search_html()],[]
            def page(self,url,marker):
                return {'url':url,'html':f'<iframe src="{SOURCE}"></iframe>' if url==DETAIL else report_html}
            def pdf(self,url):
                if self.fail: raise RuntimeError('download failed')
                return b'%PDF-test'
        with tempfile.TemporaryDirectory() as root, patch('talent_ingest.general_reader.annual_report.pages_text',return_value='Page one\fJANE TAN is Malaysian.\f'):
            store = bursa.EvidenceStore(root); browser=Browser()
            result=bursa.capture(browser,store,COMPANY,'2026-10-01','2026-10-31')
            self.assertEqual(result['status'],'captured')
            manifest=store.load(result['filings'][0]['manifest'])
            self.assertEqual(manifest['attachments'][0]['page_count'],2)
            browser.fail=True
            result=bursa.capture(browser,store,COMPANY,'2026-10-01','2026-10-31',refresh=True)
            self.assertEqual(result['status'],'partial')
            self.assertIn('download failed',result['failures'][0]['error'])

    def test_partial_search_and_detail_failure_are_reported(self):
        class Browser:
            def search(self, company, start, end, category, max_pages):
                return [listing()], [search_html()], ['page_limit_reached'] if category == 'CI,COCI' else []
            def page(self, url, marker):
                raise RuntimeError('browser unavailable')
        with tempfile.TemporaryDirectory() as root:
            result = bursa.capture(Browser(), bursa.EvidenceStore(root), COMPANY, '2026-10-01', '2026-10-31')
            self.assertEqual(result['status'], 'partial')
            self.assertTrue(result['failures'])
            self.assertEqual(result['candidates'], [])

    def test_capture_is_resumable_and_emits_verifiable_candidates(self):
        class Browser:
            calls = 0
            def search(self, company, start, end, category, max_pages):
                return ([listing()] if category == 'CI,COCI' else []), [search_html()], []
            def page(self, url, marker):
                self.calls += 1
                return {'url': url, 'html': f'<iframe src="{SOURCE}"></iframe>' if url == DETAIL else filing()}
        with tempfile.TemporaryDirectory() as root:
            browser = Browser(); store = bursa.EvidenceStore(root)
            first = bursa.capture(browser, store, COMPANY, '2026-10-01', '2026-10-31')
            second = bursa.capture(browser, store, COMPANY, '2026-10-01', '2026-10-31')
            self.assertEqual(first['status'], 'captured')
            self.assertEqual(len(first['candidates']), 1)
            self.assertEqual(first['candidates'], second['candidates'])
            self.assertEqual(browser.calls, 2)
