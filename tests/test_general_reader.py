import re
import unittest
from pathlib import Path

import requests

from talent_ingest.general_reader import access, checks, diff
from talent_ingest.general_reader import capture as capture_module
from talent_ingest.general_reader.capture import page_usable

PAGE = """# Board of Directors

### Tan Sri Dato' Ahmad Badri Mohd Zahir
Chairman

### Datuk Hisham Hamdan
Managing Director

# Senior Management

### Nurul Aini binti Hassan
Chief Financial Officer

### Lim Wei Keong
Member, Audit Committee

# Former Directors

### Rahman Osman
Director
"""


def person(pid, name, roles, honorifics=''):
    return {'id': pid, 'full_name': name, 'honorifics': honorifics, 'roles': roles}


def role(org_id, title, category='board', status='active', current=True, organization='Test Org'):
    return {'org_id': org_id, 'role_title': title, 'role_category': category, 'status': status,
            'is_current': current, 'organization': organization}


class CheckTests(unittest.TestCase):
    def test_accepts_exact_name_and_title_and_cuts_quote_from_page(self):
        row = checks.check_row({'name': 'Datuk Hisham Hamdan', 'title': 'Managing Director',
                                'section': 'Board of Directors'}, PAGE)
        self.assertEqual(row['status'], 'accepted')
        self.assertEqual(PAGE[row['quote_start']:row['quote_end']], row['quote'])
        self.assertIn('Hisham Hamdan', row['quote'])

    def test_paraphrased_name_or_title_is_held(self):
        self.assertEqual(checks.check_row({'name': 'Hisham Hamdan (Datuk)', 'title': 'Managing Director',
                                           'section': ''}, PAGE)['reason'], 'name not on page verbatim')
        row = checks.check_row({'name': 'Nurul Aini binti Hassan', 'title': 'Group CFO', 'section': ''}, PAGE)
        self.assertEqual(row['status'], 'name_only')
        self.assertEqual(row['quote'], 'Nurul Aini binti Hassan')

    def test_honorific_printed_differently_is_judged_on_the_bare_name(self):
        page = ("# Board of Directors\n\nMr Tee Choon Yeow\n\nNon-Independent Non-Executive Chairman\n\n"
                "Mr. Chuang Chee Hing, age 60\n\nChief Executive Officer\n\nDato’ Dr Fauziah Binti Mohd Taib\n\nDirector\n")
        for name, bare, title in (('Mr Tee Choon Yeow', 'Tee Choon Yeow', 'Non-Independent Non-Executive Chairman'),
                                  ('Mr Chuang Chee Hing', 'Chuang Chee Hing', 'Chief Executive Officer'),
                                  ("Dato' Dr Fauziah Binti Mohd Taib", 'Fauziah Binti Mohd Taib', 'Director')):
            row = checks.check_row({'name': name, 'title': title, 'section': 'Board of Directors'}, page)
            self.assertEqual((row['status'], row['name']), ('accepted', bare))
            self.assertIn(bare, page[row['quote_start']:row['quote_end']])

    def test_back_to_back_member_class_headings_do_not_prove_the_split(self):
        flat = "## Chairman\n\n##### Permanent Members\n\n##### Alternate Members\n\n## Nik Asyraf\n\n### Ministry of Finance\n"
        row = checks.check_row({'name': 'Nik Asyraf', 'title': 'Ministry of Finance', 'section': 'Alternate Members'}, flat)
        self.assertEqual(row['status'], 'held')
        self.assertIn('permanent/alternate', row['reason'])
        nested = "## Permanent Members\n\n## Nik Asyraf\n\n### Ministry of Finance\n\n## Alternate Members\n\n## Aini Ali\n\n### Ministry of Finance\n"
        row = checks.check_row({'name': 'Nik Asyraf', 'title': 'Ministry of Finance', 'section': 'Permanent Members'}, nested)
        self.assertNotEqual(row['status'], 'held')

    def test_bare_name_must_still_be_on_the_page(self):
        row = checks.check_row({'name': 'Mr Somebody Else', 'title': 'Director', 'section': ''}, PAGE)
        self.assertEqual(row['reason'], 'name not on page verbatim')

    def test_title_split_over_lines_is_proven_part_by_part(self):
        page = '# Senior Management\n\n### Ahmad Ridzuan\n\nHead of Department\n\nInvestment Services\n'
        row = checks.check_row({'name': 'Ahmad Ridzuan', 'title': 'Head of Department, Investment Services',
                                'section': 'Senior Management'}, page)
        self.assertEqual(row['status'], 'accepted')
        self.assertTrue(row['quote'].startswith('Ahmad Ridzuan') and row['quote'].endswith('Investment Services'))

    def test_bracketed_note_falls_back_to_the_verbatim_title(self):
        page = '# Board\n\n### Zamzuri Aziz\n\nDeputy Chairman\n\n(Ministry of Finance Representative)\n'
        row = checks.check_row({'name': 'Zamzuri Aziz', 'title': 'Deputy Chairman (Ministry of Finance Representative)',
                                'section': 'Board'}, page)
        self.assertEqual((row['status'], row['title']), ('accepted', 'Deputy Chairman'))

    def test_title_far_from_name_proves_presence_only(self):
        page = '### Aminah Salleh\n' + 'x' * 800 + '\nChief Executive Officer\n'
        self.assertEqual(checks.check_row({'name': 'Aminah Salleh', 'title': 'Chief Executive Officer',
                                           'section': ''}, page)['status'], 'name_only')

    def test_former_heading_is_held(self):
        row = checks.check_row({'name': 'Rahman Osman', 'title': 'Director', 'section': 'Former Directors'}, PAGE)
        self.assertEqual(row['reason'], 'listed under a former/past heading')

    def test_committee_role_is_report_only(self):
        row = checks.check_row({'name': 'Lim Wei Keong', 'title': 'Member, Audit Committee', 'section': ''}, PAGE)
        self.assertEqual(row['status'], 'report_only')


class IdentityTests(unittest.TestCase):
    def test_honorifics_ranks_and_suffixes_normalise(self):
        self.assertEqual(diff.person_key("YBhg. General Tan Sri Dato' Sri Azizan Ariffin RMAF (Retired)"),
                         diff.person_key('Azizan Ariffin'))
        self.assertEqual(diff.person_key('YBrs. En. Khoo Chee Hong'), 'khoo chee hong')
        self.assertEqual(diff.person_key('YBrs. Tn. Hj. Azman Abdul'), 'azman abdul')
        self.assertEqual(diff.person_key('YBrs Encik Rozaini bin Mohd Sani'), 'rozaini bin mohd sani')
        self.assertEqual(diff.person_key('Datuk Hisham Hamdan, CFA'), 'hisham hamdan')

    def test_patronymic_fallback_and_ambiguity(self):
        index = diff.build_index([person('p1', 'Rozaini Mohd Sani', []),
                                  person('p2', 'Lim Wei', []), person('p3', 'Lim Wei', [])])
        self.assertEqual(diff.match('Encik Rozaini bin Mohd Sani', *index), ('matched', 'p1'))
        self.assertEqual(diff.match('Lim Wei', *index)[0], 'ambiguous')
        self.assertEqual(diff.match('Someone Else', *index), ('none', None))


class DiffTests(unittest.TestCase):
    def rows(self, *pairs):
        return [{'status': 'accepted', 'name': n, 'title': t, 'section': '', 'quote': n,
                 'source_url': 'https://example.org/board'} for n, t in pairs]

    def test_buckets(self):
        people = [person('p1', 'Hisham Hamdan', [role('O1', 'Managing Director')], honorifics='Datuk'),
                  person('p2', 'Aini Hassan', [role('O1', 'Chief Operating Officer', 'executive')]),
                  person('p3', 'Kamal Ali', [role('O2', 'Director')]),
                  person('p4', 'Siti Noor', [role('', 'Director', organization='Test Org')]),
                  person('p5', 'Gone Person', [role('O1', 'Director')]),
                  person('p6', 'Exec Only', [role('O1', 'Chief Risk Officer', 'executive')])]
        by_id = {p['id']: p for p in people}
        rows = self.rows(('Datuk Hisham Hamdan', 'Managing Director'), ('Aini Hassan', 'Chief Financial Officer'),
                         ('Kamal Ali', 'Independent Director'), ('Siti Noor', 'Director'), ('New Face', 'Director'))
        buckets = diff.diff_company('O1', {'Test Org'}, rows, by_id, diff.build_index(people), {'board'})
        names = {k: [i.get('name') or i.get('db_name') for i in v] for k, v in buckets.items()}
        self.assertEqual(names['unchanged'], ['Datuk Hisham Hamdan', 'Siti Noor'])  # unlinked role named by text
        self.assertEqual(names['title_change'], ['Aini Hassan'])
        self.assertEqual(names['new_appointment'], ['Kamal Ali'])
        self.assertEqual(names['new_person'], ['New Face'])
        self.assertEqual(names['not_on_page'], ['Gone Person'])
        self.assertEqual(names['outside_page_scope'], ['Exec Only'])
        self.assertTrue(all(i['action'] == 'investigate_only' for i in buckets['not_on_page']))

    def test_bilingual_generic_and_name_only_rows(self):
        people = [person('p1', 'Aida Karim', [role('O1', 'Ketua Pegawai Pelaburan (Chief Investment Officer)', 'executive')]),
                  person('p2', 'Badrul Hisham', [role('O1', 'Deputy Chief of Army')]),
                  person('p3', 'Chong Mei', [role('O1', 'Director')]),
                  person('p4', 'Dollah Salleh', [role('O9', 'Director')])]
        by_id = {p['id']: p for p in people}
        rows = self.rows(('Aida Karim', 'Chief Investment Officer'), ('Badrul Hisham', 'Member'))
        rows += [{'status': 'name_only', 'name': n, 'title': 'Board of Directors', 'section': '', 'quote': n,
                  'source_url': 'https://example.org/board'} for n in ('Chong Mei', 'Dollah Salleh')]
        buckets = diff.diff_company('O1', {'Test Org'}, rows, by_id, diff.build_index(people), {'both'})
        self.assertEqual([i['name'] for i in buckets['unchanged']], ['Aida Karim'])
        self.assertEqual([i['name'] for i in buckets['confirmed_present']], ['Badrul Hisham', 'Chong Mei'])
        self.assertEqual([i['name'] for i in buckets['held_role_unverified']], ['Dollah Salleh'])
        self.assertEqual(buckets['title_change'], [])

    def test_malay_titles_committee_presence_and_name_variants(self):
        self.assertTrue(diff.titles_equivalent('Chairman', 'Pengerusi'))
        self.assertTrue(diff.titles_equivalent('Group Managing Director & Chief Executive Officer',
                                               'Pengarah Urusan Kumpulan & Ketua Pegawai Eksekutif'))
        self.assertTrue(diff.titles_equivalent('Chief Operations Officer', 'Chief Operating Officer'))
        self.assertFalse(diff.titles_equivalent('Head, Asset Development Group (ADG)', 'Head, Real Assets'))
        self.assertEqual(diff.person_key('⁠Tan Sri Shamsul Azri Bin Abu Bakar'), 'shamsul azri bin abu bakar')
        index = diff.build_index([person('p1', 'Ahmad Syuhaimy Mohd Ali', [role('O1', 'Director')])])
        self.assertEqual(diff.match('Ahmad Syuhaimy bin Haji Mohd Ali', *index), ('matched', 'p1'))
        people = [person('p2', 'Lim Wei Keong', [role('O1', 'Director')])]
        rows = [{'status': 'report_only', 'name': 'Lim Wei Keong', 'title': 'Member, Audit Committee', 'section': '',
                 'quote': '', 'source_url': 'https://example.org/board'}]
        buckets = diff.diff_company('O1', {'Test Org'}, rows, {'p2': people[0]}, diff.build_index(people), {'both'})
        self.assertEqual(buckets['not_on_page'], [])


class CutoffTests(unittest.TestCase):
    def test_section_and_page_dates_before_the_cutoff_are_held(self):
        row = checks.check_row({'name': 'Datuk Hisham Hamdan', 'title': 'Managing Director', 'section': 'Board',
                                'section_date': 'as at 31 December 2024'}, PAGE, 2026)
        self.assertEqual(row['status'], 'held')
        ok = checks.check_row({'name': 'Datuk Hisham Hamdan', 'title': 'Managing Director', 'section': 'Board',
                               'section_date': 'as at 1 March 2026'}, PAGE, 2026)
        self.assertEqual(ok['status'], 'accepted')
        self.assertEqual(checks.page_dated_before('Board of Directors as at 31 December 2024\n', 2026), [2024])
        self.assertIsNone(checks.page_dated_before('Board of Directors as at 1 July 2026\n', 2026))
        self.assertIsNone(checks.page_dated_before('Appointed in 2019 as Director\n', 2026))

    def test_two_people_in_one_single_seat_title_are_both_held(self):
        rows = [{'status': 'accepted', 'name': n, 'title': 'Chief Financial Officer', 'source_sha256': 'a'}
                for n in ('Aida Karim', 'Badrul Hisham')]
        rows.append({'status': 'accepted', 'name': 'Ahmad Zulqarnain Bin Onn', 'title': 'Chief Executive Officer',
                     'source_sha256': 'a'})
        rows.append({'status': 'accepted', 'name': 'Ahmad Zulqarnain Onn', 'title': 'Chief Executive Officer',
                     'source_sha256': 'a'})
        checks.mark_conflicts(rows)
        self.assertEqual([r['status'] for r in rows], ['held', 'held', 'accepted', 'accepted'])
        self.assertTrue(diff.titles_equivalent('Head, Group Sustainability & Advocacy, Managing Director’s Office',
                                               "Head, Group Sustainability and Advocacy, Managing Director's Office"))


class CaptureGateTests(unittest.TestCase):
    def test_error_and_short_pages_are_rejected(self):
        self.assertFalse(page_usable('# Halaman Ini Tidak Dapat Dipaparkan\n' + 'x' * 2000, 200)[0])
        self.assertFalse(page_usable('# Board\n' + 'x' * 100, 200)[0])
        self.assertFalse(page_usable('# Board\n' + 'x' * 2000, 404)[0])
        self.assertTrue(page_usable('# Board of Directors\n' + 'Name Title\n' * 300, 200)[0])


class FakeResponse:
    def __init__(self, status_code, body='', headers=None):
        self.status_code, self.body, self.headers = status_code, body, headers or {}


def fake_get(routes, calls):
    def get(url):
        calls.append(url)
        result = routes[url]
        if isinstance(result, Exception):
            raise result
        return result, result.body
    return get


class AccessGateTests(unittest.TestCase):
    def gate(self, routes):
        calls = []
        return access.Gate(get=fake_get(routes, calls), sleep=lambda s: None, clock=lambda: 0.0), calls

    def test_only_a_plain_200_without_challenge_is_allowed(self):
        ok = FakeResponse(200, '<html><title>Board of Directors</title></html>')
        routes = {'https://a.my/robots.txt': FakeResponse(404), 'https://a.my/board': ok,
                  'https://a.my/cf': FakeResponse(403, '<title>Just a moment...</title>', {'cf-mitigated': 'challenge'}),
                  'https://a.my/waf': FakeResponse(202, '', {'x-amzn-waf-action': 'challenge'}),
                  'https://a.my/body': FakeResponse(503, '<script src="/cdn-cgi/challenge-platform/x.js">'),
                  'https://a.my/inject': FakeResponse(200, '<title>Board</title><script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js">'),
                  'https://a.my/imperva': FakeResponse(200, '<html>Request unsuccessful. Incapsula incident ID: 1-2</html>'),
                  'https://a.my/403': FakeResponse(403, 'Forbidden'), 'https://a.my/404': FakeResponse(404),
                  'https://a.my/down': requests.ConnectionError()}
        gate, calls = self.gate(routes)
        reasons = {path: gate.check(f'https://a.my/{path}')['reason']
                   for path in ('board', 'cf', 'waf', 'body', 'inject', 'imperva', '403', '404', 'down')}
        self.assertEqual(reasons, {'board': 'ok', 'cf': 'bot_challenge', 'waf': 'bot_challenge',
                                   'body': 'bot_challenge', 'inject': 'ok', 'imperva': 'bot_challenge',
                                   '403': 'plain_request_http_403',
                                   '404': 'plain_request_http_404', 'down': 'plain_request_failed: ConnectionError'})
        self.assertEqual(calls.count('https://a.my/robots.txt'), 1)

    def test_robots_rules(self):
        robots = FakeResponse(200, 'User-agent: *\nDisallow: /private\n\nUser-agent: TalentIntelligenceBot\nDisallow: /board\n')
        routes = {'https://b.my/robots.txt': robots, 'https://b.my/about': FakeResponse(200, 'ok'),
                  'https://c.my/robots.txt': FakeResponse(503), 'https://d.my/robots.txt': FakeResponse(403)}
        gate, calls = self.gate(routes)
        self.assertEqual(gate.check('https://b.my/board')['reason'], 'robots_disallowed')
        self.assertEqual(gate.check('https://b.my/about')['reason'], 'ok')
        self.assertTrue(gate.check('https://c.my/x')['reason'].startswith('robots_unreachable'))
        routes['https://d.my/x'] = FakeResponse(200, 'fine')
        self.assertEqual(gate.check('https://d.my/x')['reason'], 'ok')
        self.assertNotIn('https://b.my/board', calls)

    def test_held_page_never_reaches_firecrawl(self):
        class Held:
            def check(self, url):
                return {'allowed': False, 'reason': 'bot_challenge', 'status_code': 403}
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(capture_module, 'scrape') as scrape:
            _, meta = capture_module.capture_company(
                {'company': 'Test Org', 'org_id': 'ORG1', 'website': 'https://a.my'},
                [{'url': 'https://a.my/board', 'scope': 'both'}], 'key', Path(tmp), Held())
        scrape.assert_not_called()
        self.assertEqual((meta[0]['usable'], meta[0]['access']), (False, 'bot_challenge'))


class MalformedCharsetTests(unittest.TestCase):
    def test_unknown_charset_falls_back_to_utf8(self):
        from unittest import mock

        class Streamed:
            status_code, headers, encoding = 200, {}, 'utf-8,text/html'

            def iter_content(self, size):
                yield 'Board of Directors'.encode()

            def close(self):
                pass
        with mock.patch.object(access._session, 'get', return_value=Streamed()):
            self.assertEqual(access._get('https://a.my/board')[1], 'Board of Directors')


class FirecrawlProxyTests(unittest.TestCase):
    def test_scrape_pins_basic_proxy(self):
        from unittest import mock
        reply = mock.Mock(status_code=200, ok=True, headers={})
        reply.json.return_value = {'data': {'markdown': 'x', 'metadata': {'statusCode': 200}}}
        with mock.patch.object(capture_module.requests, 'post', return_value=reply) as post:
            capture_module.scrape('https://a.my/board', 'key')
        self.assertEqual(post.call_args.kwargs['json']['proxy'], 'basic')


class LatestModelTests(unittest.TestCase):
    def test_newest_sonnet_is_chosen(self):
        from types import SimpleNamespace as M
        from unittest import mock
        from talent_ingest.general_reader import extract
        client = mock.Mock()
        client.models.list.return_value = [M(id='claude-sonnet-5', created_at=1), M(id='claude-opus-9', created_at=9),
                                           M(id='claude-sonnet-5-5', created_at=5), M(id='claude-haiku-4-5', created_at=7)]
        self.assertEqual(extract.latest_model(client), 'claude-sonnet-5-5')
        client.models.list.return_value = [M(id='claude-opus-9', created_at=9)]
        with self.assertRaises(RuntimeError):
            extract.latest_model(client)


class AnnualReportTests(unittest.TestCase):
    def test_page_ranges_sections_and_cutoff(self):
        from talent_ingest.general_reader import annual_report as ar
        self.assertEqual((ar.page_range('22-29'), ar.page_range('4'), ar.page_range(''), ar.page_range('https://x')),
                         ((22, 29), (4, 4), None, None))
        entry = {'board': {'pdf_pages': '10-12'}, 'management': {'pdf_pages': '13-14'},
                 'corporate_information': {'pdf_pages': '3'}, 'report_date': '2026-04', 'as_at': ''}
        self.assertEqual(ar.section_pages(entry, 'management'), [('management', 'management', 13, 14)])
        self.assertEqual([s[0] for s in ar.section_pages(entry, 'board')], ['board', 'corporate_information'])
        self.assertTrue(ar.report_is_current(entry, {}))
        self.assertTrue(ar.report_is_current({**entry, 'report_date': ''}, {'financial_year': 'FY2025'}))
        self.assertFalse(ar.report_is_current({**entry, 'report_date': '2025-05'}, {'financial_year': 'FY2024'}))

    def test_html_report_is_skipped_before_any_download(self):
        from talent_ingest.general_reader import annual_report as ar

        class NoGate:
            def check(self, url):
                raise AssertionError('must not fetch')
        entry = {'report_url': 'https://x.my/ar/', 'board': {'pdf_pages': 'https://x.my/ar/board'}}
        pages, meta = ar.capture_report(entry, {}, 'board', NoGate(), '.')
        self.assertEqual((pages, meta['usable']), ([], False))


class ExtractionReuseTests(unittest.TestCase):
    def test_saved_extraction_is_kept_across_models_but_not_across_prompts_or_pages(self):
        from talent_ingest.general_reader import extract
        old = {'model': 'claude-sonnet-5', 'sha256': 'p1', 'prompt_sha256': extract.prompt_sha256('claude-sonnet-5')}
        self.assertTrue(extract.reusable(old, 'p1'))
        self.assertFalse(extract.reusable(old, 'p2'))
        self.assertFalse(extract.reusable({**old, 'prompt_sha256': 'stale'}, 'p1'))
        self.assertFalse(extract.reusable({}, 'p1'))


class NoWritePathTests(unittest.TestCase):
    def test_package_has_no_database_or_mutating_http_calls(self):
        source = '\n'.join(p.read_text(encoding='utf-8') for p in
                           (Path(__file__).resolve().parents[1] / 'talent_ingest' / 'general_reader').glob('*.py'))
        for pattern in (r'pocketbase import Client', r'\bClient\.from_env', r'requests\.(patch|put|delete)',
                        r'/api/collections/.*/records', r'put_immutable'):
            self.assertIsNone(re.search(pattern, source), pattern)


if __name__ == '__main__':
    unittest.main()
