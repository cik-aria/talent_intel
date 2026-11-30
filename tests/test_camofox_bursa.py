import base64
import unittest
from unittest.mock import patch

from talent_ingest.camofox_bursa import CamofoxBrowser, CamofoxError
from test_bursa import COMPANY, PDF, search_html


class FakeBrowser(CamofoxBrowser):
    def __init__(self):
        super().__init__(wait_seconds=.05)
        self.calls = []
        self.downloads = []
        self.html = search_html()

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if path == '/tabs': return {'tabId':'test-tab'}
        if path.endswith('/downloads'): return {'downloads':self.downloads}
        if path.endswith('/fetch-current-resource'): raise RuntimeError('no PDF resource')
        return {'ok':True}

    def evaluate(self, tab, expression):
        if 'querySelectorAll(\'option\')' in expression: return {'company_label':COMPANY['company']+' (5250)'}
        return {'url':'https://www.bursamalaysia.com/market_information/announcements/company_announcement',
                'html':self.html, 'ready':True, 'draw':1}


class TransportTests(unittest.TestCase):
    def test_navigation_busy_during_read_is_retried_within_wait(self):
        browser=FakeBrowser()
        ready={'url':'https://www.bursamalaysia.com/','ready':True,'html':'done'}
        with patch.object(browser,'evaluate',side_effect=[CamofoxError(409,'navigation busy'),ready]), patch('time.sleep'):
            self.assertEqual(browser.wait('t','expression')['html'],'done')

    def test_search_wait_rejects_ready_table_before_submitted_draw(self):
        browser = FakeBrowser()
        old = {'url':'https://www.bursamalaysia.com/', 'html':'old', 'ready':True, 'draw':0}
        new = {**old,'html':'new','draw':1}
        with patch.object(browser,'evaluate',side_effect=[old,new]), patch('time.sleep'):
            self.assertEqual(browser.wait('t','expression',draw=1)['html'],'new')

    def test_pdf_bytes_are_read_from_browser_and_tab_is_closed(self):
        browser = FakeBrowser()
        browser.downloads = [{'url':PDF, 'dataBase64':base64.b64encode(b'%PDF-data').decode()}]
        self.assertEqual(browser.pdf(PDF), b'%PDF-data')
        self.assertEqual(browser.calls[-1][:2], ('DELETE','/tabs/test-tab'))

    def test_wrong_download_non_pdf_and_missing_data_are_rejected(self):
        for row in [{'url':'https://evil.test/a.pdf','dataBase64':'JVBERi0='},
                    {'url':PDF,'dataBase64':base64.b64encode(b'blocked HTML').decode()},
                    {'url':PDF,'dataSkipped':'max_bytes_exceeded'}]:
            browser = FakeBrowser(); browser.downloads = [row]
            with self.assertRaises(ValueError): browser.pdf(PDF)
            self.assertEqual(browser.calls[-1][0], 'DELETE')

    def test_page_timeout_closes_its_tab(self):
        browser = FakeBrowser()
        with patch.object(browser, 'evaluate', return_value={'ready':False}), self.assertRaises(TimeoutError):
            browser.page('https://www.bursamalaysia.com/', '#main')
        self.assertEqual(browser.calls[-1][0], 'DELETE')

    def test_page_limit_records_incomplete_search(self):
        browser = FakeBrowser()
        browser.html = search_html(info='Showing 1 to 1 of 2 entries')
        rows, pages, errors = browser.search(COMPANY, '2026-10-01','2026-10-31','CI,COCI',1)
        self.assertEqual(len(rows),1)
        self.assertEqual(errors,['page_limit_reached'])
        self.assertEqual(browser.calls[-1][0], 'DELETE')

    def test_company_dropdown_whitespace_does_not_break_identity(self):
        browser=FakeBrowser(); original=browser.evaluate
        def evaluate(tab,expression):
            result=original(tab,expression)
            if 'company_label' in result: result['company_label']='\n  '+result['company_label']+'  \n'
            return result
        with patch.object(browser,'evaluate',side_effect=evaluate):
            rows,_,errors=browser.search(COMPANY,'2026-10-01','2026-10-31','CI,COCI',1)
        self.assertEqual(len(rows),1)
        self.assertEqual(errors,[])

    def test_invalid_query_is_rejected_before_opening_browser(self):
        browser = FakeBrowser()
        with self.assertRaises(ValueError): browser.search(COMPANY,'2026-11-01','2026-10-01','CI,COCI',10)
        self.assertEqual(browser.calls, [])
