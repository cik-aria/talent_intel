"""The sources list: address rules, seeding, pull receipts, and the admin-checked routes on disposable PocketBase 0.22.14."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import requests

from talent_ingest import data_sources as ds
from tests.relational_fixture import DEFAULT_BINARY, Fixture

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'Synthetic9_account_password!'


class AddressTests(unittest.TestCase):
    def test_spellings_of_one_page_share_a_key(self):
        keys = {ds.canonical_url(u) for u in ('https://WWW.Example.com.my/board/', 'http://www.example.com.my/board',
                                              'https://www.example.com.my/board#team', ' https://www.example.com.my:443/board ')}
        self.assertEqual(keys, {'www.example.com.my/board'})

    def test_query_and_other_ports_are_kept(self):
        self.assertEqual(ds.canonical_url('https://a.example.my:8443/x?id=3'), 'a.example.my:8443/x?id=3')

    def test_refuses_private_numeric_login_and_non_web_addresses(self):
        for bad in ('', 'ftp://a.example.my/x', 'https://localhost/x', 'https://10.0.0.5/x', 'https://intranet.corp/x',
                    'https://user:pw@a.example.my/x', 'https://a.example.my/has space', 'https://nodot/x',
                    'https://[::1]/x', 'https://a.example.my/' + 'x' * 600, 'javascript:alert(1)'):
            with self.assertRaises(ValueError, msg=bad):
                ds.canonical_url(bad)


class SeedTests(unittest.TestCase):
    ORGS = [{'org_id': 'ORG1', 'name': 'Alpha Bhd', 'leadership_url': 'https://alpha.example.my/board'},
            {'org_id': 'ORG2', 'name': 'Beta Bhd', 'leadership_url': 'https://beta.example.my/a | https://beta.example.my/b'},
            {'org_id': 'ORG3', 'name': 'Gamma Bhd', 'leadership_url': 'https://gamma.example.my/old'},
            {'org_id': 'ORG4', 'name': 'Delta Bhd', 'leadership_url': ''}]
    CONFIG = {'_comment': 'x',
              'ORG3': {'pages': [{'url': 'https://gamma.example.my/new', 'scope': 'board'}], 'exclude_sections': ['Trustees']},
              'ORG4': [{'url': 'https://delta.example.my/team', 'scope': 'management'}]}

    def test_configured_pages_win_over_the_organisation_url_and_every_page_is_listed_once(self):
        rows = [r for r in ds.seed_rows(self.CONFIG, self.ORGS) if r['kind'] == 'company_page']
        urls = {r['url'] for r in rows}
        self.assertEqual(urls, {'https://alpha.example.my/board', 'https://beta.example.my/a', 'https://beta.example.my/b',
                                'https://gamma.example.my/new', 'https://delta.example.my/team'})
        gamma = [r for r in rows if r['org_id'] == 'ORG3'][0]
        self.assertEqual((gamma['scope'], gamma['exclude_sections']), ('board', ['Trustees']))
        self.assertEqual(len({r['url_key'] for r in rows}), len(rows))

    def test_only_feeds_that_code_fetches_are_added(self):
        feeds = [r for r in ds.seed_rows({}, []) if r['added_by'] == 'seed']
        self.assertTrue(feeds and all(r['puller'] for r in feeds))
        hand = [r for r in ds.seed_rows({}, []) if r['added_by'] != 'seed']
        self.assertEqual([r['url_key'] for r in hand], ['example.org'])

    def test_receipts_come_from_saved_run_captures_and_blocked_pages_keep_their_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            checks = Path(tmp) / 'var' / 'general_reader_x' / 'checks'
            checks.mkdir(parents=True)
            (checks / 'ORG1.json').write_text(json.dumps({'capture': [
                {'url': 'https://alpha.example.my/board', 'fetched_at': '2026-09-28T10:00:00Z', 'usable': True, 'access': 'ok'},
                {'url': 'https://alpha.example.my/board/', 'fetched_at': '2026-11-23T05:30:00.5Z', 'usable': True, 'access': 'ok'},
                {'url': 'https://beta.example.my/a', 'fetched_at': '2026-11-23T05:31:00Z', 'usable': False,
                 'access': 'bot_challenge', 'reason': 'access gate: bot_challenge'}]}), encoding='utf-8')
            receipts = ds.receipts_from_runs(tmp)
        with tempfile.TemporaryDirectory() as one:
            (Path(one) / 'checks').mkdir()
            (Path(one) / 'checks' / 'ORG1.json').write_text(json.dumps({'capture': [
                {'url': 'https://alpha.example.my/board', 'fetched_at': '2026-12-01T00:00:00Z', 'usable': False,
                 'access': 'bot_challenge', 'reason': 'access gate: bot_challenge'}]}), encoding='utf-8')
            single = ds.receipts_from_runs_in(one)
        self.assertEqual(single['alpha.example.my/board'], {'attempt': '2026-12-01 00:00:00.000Z', 'success': '',
                                                            'status': 'blocked: access gate: bot_challenge'})
        rows = ds.apply_receipts(ds.seed_rows(self.CONFIG, self.ORGS), receipts)
        alpha = [r for r in rows if r['url'].endswith('alpha.example.my/board')][0]
        beta = [r for r in rows if r['url'].endswith('beta.example.my/a')][0]
        self.assertEqual((alpha['last_pull_at'][:10], alpha['last_pull_status']), ('2026-11-23', 'ok'))
        self.assertEqual((beta['last_pull_at'], beta['last_attempt_at'][:10]), ('', '2026-11-23'))
        self.assertEqual(beta['last_pull_status'], 'blocked: access gate: bot_challenge')

    def test_active_company_pages_rebuild_the_reader_shape_and_skip_disabled_rows(self):
        rows = [{'kind': 'company_page', 'active': True, 'org_id': 'ORG3', 'url': 'https://g/new', 'scope': 'board',
                 'exclude_sections': ['Trustees']},
                {'kind': 'company_page', 'active': False, 'org_id': 'ORG3', 'url': 'https://g/old', 'scope': 'both'},
                {'kind': 'bursa', 'active': True, 'org_id': '', 'url': 'https://b'}]
        self.assertEqual(ds.active_company_pages(rows),
                         {'ORG3': {'pages': [{'url': 'https://g/new', 'scope': 'board'}], 'exclude_sections': ['Trustees']}})


class ReaderTests(unittest.TestCase):
    class Fake:
        def __init__(self, rows=None, missing=False): self.rows, self.missing = rows or [], missing
        def get_json(self, path, params):
            if self.missing:
                raise RuntimeError('PocketBase read failed: HTTP 404')
            return {'items': self.rows, 'totalPages': 1}

    ROW = {'kind': 'company_page', 'active': True, 'org_id': 'ORG1', 'url': 'https://a.example.my/board', 'scope': 'board'}

    def test_reader_uses_the_list_and_a_removed_page_is_not_read_from_the_organisation_url(self):
        from talent_ingest.general_reader.__main__ import _pages
        config, source = ds.reader_config(ROOT, self.Fake([self.ROW, {**self.ROW, 'org_id': 'ORG2', 'active': False}]))
        self.assertEqual(source, 'data_sources')
        org2 = {'org_id': 'ORG2', 'leadership_url': 'https://b.example.my/old'}
        self.assertEqual(_pages({'org_id': 'ORG1'}, config, True), [{'url': 'https://a.example.my/board', 'scope': 'board'}])
        self.assertEqual(_pages(org2, config, True), [])
        self.assertEqual(_pages(org2, config), [{'url': 'https://b.example.my/old', 'scope': 'both'}])

    def test_before_the_collection_exists_the_json_file_is_used_and_says_so(self):
        config, source = ds.reader_config(ROOT, self.Fake(missing=True))
        self.assertIn('config/leadership_pages.json', source)
        self.assertIn('ORG00001', config)


@unittest.skipUnless(Path(os.getenv('TALENT_RELATIONAL_PB_BINARY', str(DEFAULT_BINARY))).is_file(),
                     'PocketBase 0.22.14 fixture binary required')
class RouteTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(hooks=ROOT / 'pb_hooks/talent_sources.pb.js')
        self.addCleanup(self.fixture.close)
        shutil.copy2(ROOT / 'pb_hooks/talent_sources_lib.js', self.fixture.hooks / 'talent_sources_lib.js')
        self.fixture.close()
        self.fixture.start()
        self.url, self.client = self.fixture.url, self.fixture.client
        users = self.client.request('GET', '/api/collections/users')
        schema = users['schema']
        if not any(f['name'] == 'role' for f in schema):
            schema.append({'name': 'role', 'type': 'text', 'required': False, 'options': {}})
        self.client.request('PATCH', '/api/collections/users', {'schema': schema})
        self.client.request('POST', '/api/collections', {'name': 'organisations', 'type': 'base', 'schema': [
            {'name': 'org_id', 'type': 'text'}, {'name': 'name', 'type': 'text'}]})
        self.client.request('POST', '/api/collections/organisations/records', {'org_id': 'ORG1', 'name': 'Alpha Bhd'})
        self.assertTrue(ds.create_collection(self.client.request))
        self.assertFalse(ds.create_collection(self.client.request))
        rows = ds.seed_rows({}, [{'org_id': 'ORG1', 'name': 'Alpha Bhd', 'leadership_url': 'https://alpha.example.my/board'}])
        self.assertEqual(ds.seed_collection(self.client.request, rows), len(rows))
        self.assertEqual(ds.seed_collection(self.client.request, rows), 0)
        self.admin = self.make_user('admin@example.test', 'admin')
        self.reader = self.make_user('reader@example.test', 'user')

    def make_user(self, email, role):
        self.client.request('POST', '/api/collections/users/records', {
            'email': email, 'name': email.split('@')[0], 'role': role, 'password': PASSWORD, 'passwordConfirm': PASSWORD})
        response = requests.post(self.url + '/api/collections/users/auth-with-password',
                                 json={'identity': email, 'password': PASSWORD}, timeout=10)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['token']

    def call(self, method, path='', body=None, token=None):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        return requests.request(method, self.url + '/api/talent/sources' + path, json=body, headers=headers, timeout=15)

    def new(self, **extra):
        return {'name': 'Beta page', 'url': 'https://beta.example.my/board', 'kind': 'company_page', 'org_id': 'ORG1',
                'scope': 'board', 'notes': '', **extra}

    def test_any_signed_in_account_reads_but_anonymous_cannot(self):
        self.assertEqual(self.call('GET').status_code, 401)
        response = self.call('GET', token=self.reader)
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()['items'][0]
        self.assertIn('last_pull_at', item)
        self.assertNotIn('url_key', item)
        self.assertEqual(self.call('GET', token=self.fixture.token).status_code, 403)

    def test_only_a_current_admin_adds_disables_and_restores(self):
        self.assertEqual(self.call('POST', body=self.new(), token=self.reader).status_code, 403)
        added = self.call('POST', body=self.new(), token=self.admin)
        self.assertEqual(added.status_code, 201, added.text)
        item = added.json()['item']
        self.assertEqual((item['active'], item['added_by']), (True, 'admin@example.test'))
        self.assertEqual(self.call('POST', '/' + item['id'] + '/disable', {'expected_updated': item['updated']},
                                   self.reader).status_code, 403)
        gone = self.call('POST', '/' + item['id'] + '/disable', {'expected_updated': item['updated']}, self.admin)
        self.assertEqual(gone.status_code, 200, gone.text)
        self.assertFalse(gone.json()['item']['active'])
        self.assertEqual(gone.json()['item']['disabled_by'], 'admin@example.test')
        stale = self.call('POST', '/' + item['id'] + '/restore', {'expected_updated': item['updated']}, self.admin)
        self.assertEqual((stale.status_code, stale.json()['error']), (409, 'source_changed'))
        back = self.call('POST', '/' + item['id'] + '/restore', {'expected_updated': gone.json()['item']['updated']}, self.admin)
        self.assertTrue(back.json()['item']['active'])
        record = self.client.request('GET', '/api/collections/data_sources/records/' + item['id'])
        self.assertEqual(record['url_key'], 'beta.example.my/board')

    def test_duplicate_removed_and_bad_input_are_refused(self):
        first = self.call('POST', body=self.new(), token=self.admin).json()['item']
        again = self.call('POST', body=self.new(url='http://BETA.example.my/board/'), token=self.admin)
        self.assertEqual((again.status_code, again.json()['error']), (409, 'source_exists'))
        self.call('POST', '/' + first['id'] + '/disable', {'expected_updated': first['updated']}, self.admin)
        removed = self.call('POST', body=self.new(), token=self.admin)
        self.assertEqual((removed.status_code, removed.json()['error']), (409, 'source_disabled'))
        for body, code in ((self.new(url='https://localhost/x'), 'invalid_url'), (self.new(url='https://10.1.1.1/x'), 'invalid_url'),
                           (self.new(url='ftp://a.example.my/x'), 'invalid_url'), (self.new(kind='made_up'), 'invalid_kind'),
                           (self.new(org_id='NOPE', url='https://c.example.my/x'), 'unknown_organisation'),
                           (self.new(org_id='', url='https://c.example.my/x'), 'organisation_required'),
                           (self.new(scope='', url='https://c.example.my/x'), 'invalid_scope'),
                           (self.new(kind='news', scope='board', org_id='', url='https://c.example.my/x'), 'invalid_scope'),
                           (self.new(name=' ', url='https://c.example.my/x'), 'invalid_name')):
            response = self.call('POST', body=body, token=self.admin)
            self.assertEqual((response.status_code, response.json()['error']), (400, code), body)
        extra = self.call('POST', body={**self.new(url='https://c.example.my/x'), 'active': False}, token=self.admin)
        self.assertEqual(extra.json()['error'], 'invalid_fields')
        news = self.call('POST', body=self.new(kind='news', scope='', org_id='', url='https://news.example.my/feed'), token=self.admin)
        self.assertEqual(news.status_code, 201, news.text)

    def test_import_checks_every_row_first_and_adds_only_the_good_ones(self):
        rows = [self.new(name='Good one', url='https://one.example.my/board'),
                self.new(name='Same again', url='http://ONE.example.my/board/'),
                self.new(name='Private', url='https://localhost/x'),
                self.new(name='Bad org', url='https://two.example.my/b', org_id='NOPE'),
                self.new(name='Feed', url='https://news.example.my/feed', kind='news', scope='', org_id=''),
                self.new(name='Already listed', url='https://alpha.example.my/board')]
        before = self.client.request('GET', '/api/collections/data_sources/records?perPage=1')['totalItems']
        self.assertEqual(self.call('POST', '/import', {'rows': rows, 'dry_run': True}, self.reader).status_code, 403)
        dry = self.call('POST', '/import', {'rows': rows, 'dry_run': True}, self.admin)
        self.assertEqual(dry.status_code, 200, dry.text)
        self.assertEqual([r['status'] for r in dry.json()['results']],
                         ['would_add', 'rejected', 'rejected', 'rejected', 'would_add', 'rejected'])
        self.assertEqual(self.client.request('GET', '/api/collections/data_sources/records?perPage=1')['totalItems'], before)
        real = self.call('POST', '/import', {'rows': rows, 'dry_run': False}, self.admin).json()
        self.assertEqual((real['added'], real['rejected']), (2, 4))
        self.assertEqual(self.client.request('GET', '/api/collections/data_sources/records?perPage=1')['totalItems'], before + 2)
        errors = {r['row']: r['error'] for r in real['results'] if r['status'] == 'rejected'}
        self.assertEqual(errors, {1: 'repeated_in_file', 2: 'invalid_url', 3: 'unknown_organisation', 5: 'source_exists'})
        for bad in ({'rows': [], 'dry_run': True}, {'rows': [self.new()] * 501, 'dry_run': True}, {'rows': [self.new()]},
                    {'rows': 'x', 'dry_run': True}):
            self.assertEqual(self.call('POST', '/import', bad, self.admin).status_code, 400)
        odd = self.call('POST', '/import', {'rows': [{'name': 'x'}], 'dry_run': True}, self.admin).json()
        self.assertEqual(odd['results'][0]['error'], 'invalid_fields')

    def test_edit_changes_fields_resets_pull_record_only_when_the_address_moves_and_refuses_clashes(self):
        listing = self.call('GET', token=self.admin).json()['items']
        seeded = [i for i in listing if i['url'] == 'https://alpha.example.my/board'][0]
        class Client:
            url, token = self.url, self.fixture.token
        ds.record_pull(Client, seeded['url'], ok=True, at='2026-11-30T01:00:00Z')
        other = self.call('POST', body=self.new(), token=self.admin).json()['item']
        seeded = [i for i in self.call('GET', token=self.admin).json()['items'] if i['id'] == seeded['id']][0]
        body = lambda item, **x: {'name': item['name'], 'url': item['url'], 'kind': item['kind'], 'org_id': item['org_id'],
                                   'scope': item['scope'], 'notes': item['notes'], 'expected_updated': item['updated'], **x}
        path = '/' + seeded['id'] + '/edit'
        self.assertEqual(self.call('POST', path, body(seeded, name='X'), self.reader).status_code, 403)
        renamed = self.call('POST', path, body(seeded, name='Alpha renamed', scope='management', notes='checked'), self.admin)
        self.assertEqual(renamed.status_code, 200, renamed.text)
        item = renamed.json()['item']
        self.assertEqual((item['name'], item['scope'], item['notes']), ('Alpha renamed', 'management', 'checked'))
        self.assertTrue(item['last_pull_at'].startswith('2026-11-30'))      # same address: pull record kept
        clash = self.call('POST', path, body(item, url='http://BETA.example.my/board/'), self.admin)
        self.assertEqual((clash.status_code, clash.json()['error']), (409, 'source_exists'))
        stale = self.call('POST', path, body(seeded, name='Late'), self.admin)
        self.assertEqual((stale.status_code, stale.json()['error']), (409, 'source_changed'))
        moved = self.call('POST', path, body(item, url='https://alpha.example.my/new-board'), self.admin).json()['item']
        self.assertEqual((moved['last_pull_at'], moved['last_pull_status']), ('', ''))   # new address: no pull record
        row = self.client.request('GET', '/api/collections/data_sources/records/' + seeded['id'])
        self.assertEqual(row['url_key'], 'alpha.example.my/new-board')
        bad = self.call('POST', path, body(moved, kind='news'), self.admin)             # news must not keep a board scope
        self.assertEqual((bad.status_code, bad.json()['error']), (400, 'invalid_scope'))
        self.assertEqual(self.call('POST', path, {**body(moved), 'active': True}, self.admin).json()['error'], 'invalid_fields')
        self.assertEqual(other['active'], True)

    def test_collection_has_no_public_rules_and_receipts_write_only_receipt_fields(self):
        collection = self.client.request('GET', '/api/collections/data_sources')
        for rule in ('listRule', 'viewRule', 'createRule', 'updateRule', 'deleteRule'):
            self.assertIsNone(collection[rule])
        listing = self.client.request('GET', '/api/collections/data_sources/records?perPage=1')['items'][0]
        direct = requests.get(self.url + '/api/collections/data_sources/records', headers={'Authorization': self.admin})
        self.assertIn(direct.status_code, (400, 403))
        class Client:  # the same shape talent_ingest.pocketbase.Client has
            url, token = self.url, self.fixture.token
        self.assertTrue(ds.record_pull(Client, listing['url'], ok=True, at='2026-11-30T01:02:03Z'))
        self.assertFalse(ds.record_pull(Client, 'https://not-listed.example.my/x', ok=True))
        row = self.client.request('GET', '/api/collections/data_sources/records/' + listing['id'])
        self.assertEqual((row['last_pull_at'][:10], row['last_pull_status'], row['active']), ('2026-11-30', 'ok', True))
        self.assertTrue(ds.record_pull(Client, listing['url'], ok=False, status='bot_challenge', at='2026-12-01T00:00:00Z'))
        row = self.client.request('GET', '/api/collections/data_sources/records/' + listing['id'])
        self.assertEqual((row['last_pull_at'][:10], row['last_attempt_at'][:10], row['last_pull_status']),
                         ('2026-11-30', '2026-12-01', 'blocked: bot_challenge'))


if __name__ == '__main__':
    unittest.main()
