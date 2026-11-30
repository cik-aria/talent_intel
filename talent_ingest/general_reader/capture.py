"""Capture each company's registered board/management pages through Firecrawl, after the
plain-request access gate in access.py allows them.

Pages go into the immutable artifacts store (content-addressed blobs + one manifest per
company). Firecrawl's HTTP status and title are kept in capture_meta.json because the
store discards them, and a dead page must be reported as a capture failure, never sent to
the model as an empty roster.
"""
import random
import re
import time

import requests

from ..artifacts import check_source_content, save_snapshot, utc_now
from ..local_verification import fold_apostrophes

FC_API = 'https://api.firecrawl.dev/v2'
TRANSIENT = {429, 500, 502, 503, 504}
MAX_RETRIES = 3
MIN_CHARS = 1500
ROSTER_WORDS = re.compile(r'(?i)\b(directors?|chairman|chairperson|chief|officers?|president|pengarah|pengerusi|ketua|trustees?)\b')
MALAY_ERRORS = re.compile(r'halaman ini tidak dapat dipaparkan|halaman tidak dijumpai|tidak ditemui', re.I)


def scrape(url, api_key, wait_ms=3000, main_only=True):
    # Many roster pages draw their names with JavaScript after load; wait for them. The proxy is
    # pinned to 'basic': 'auto' may retry a refused fetch through stealth proxies, which would get
    # past the same bot checks the access gate holds pages for.
    body = {'url': url, 'formats': ['markdown'], 'maxAge': 0, 'onlyMainContent': main_only, 'waitFor': wait_ms,
            'proxy': 'basic'}
    for attempt in range(MAX_RETRIES + 1):
        try:
            r = requests.post(f'{FC_API}/scrape', headers={'Authorization': f'Bearer {api_key}'},
                              json=body, timeout=180)
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES:
                return {'error': f'network: {type(exc).__name__}'}
            time.sleep(2 * 2 ** attempt + random.uniform(0, 1))
            continue
        if r.status_code in TRANSIENT and attempt < MAX_RETRIES:
            time.sleep(float(r.headers.get('Retry-After') or 2 * 2 ** attempt + random.uniform(0, 1)))
            continue
        if not r.ok:
            return {'error': f'firecrawl HTTP {r.status_code}: {r.text[:200]}'}
        data = r.json().get('data') or {}
        meta = data.get('metadata') or {}
        return {'markdown': data.get('markdown') or '', 'status_code': meta.get('statusCode'),
                'title': meta.get('title'), 'source_url': meta.get('sourceURL') or meta.get('url')}
    return {'error': 'retries exhausted'}


def page_usable(markdown, status_code):
    if status_code != 200:
        return False, f'page HTTP status {status_code}'
    try:
        check_source_content(fold_apostrophes(markdown))
    except ValueError as exc:
        return False, str(exc)
    if MALAY_ERRORS.search(markdown[:5000]):
        return False, 'Malay error page'
    if len(markdown) < MIN_CHARS:
        return False, f'too short to be a roster ({len(markdown)} chars)'
    return True, None


def capture_company(org, pages, api_key, store, gate):
    """Scrape every registered page for one company; unusable pages become failures.
    A page the access gate holds is recorded as a failure and never sent to Firecrawl."""
    captured, failures, meta = [], [], []
    for page in pages:
        access = gate.check(page['url'])
        if not access['allowed']:
            reason = f"access gate: {access['reason']}"
            meta.append({'url': page['url'], 'scope': page['scope'], 'fetched_at': utc_now(),
                         'status_code': access['status_code'], 'title': None, 'chars': 0,
                         'usable': False, 'reason': reason, 'access': access['reason']})
            failures.append({'url': page['url'], 'stage': 'access_gate', 'error': reason})
            continue
        result = scrape(page['url'], api_key)
        if 'error' not in result and (len(result['markdown']) < MIN_CHARS or not ROSTER_WORDS.search(result['markdown'])):
            # Too short, or the main-content filter dropped the roster: take the whole page.
            result = scrape(page['url'], api_key, wait_ms=10000, main_only=False)
        fetched_at = utc_now()
        if 'error' in result:
            ok, reason = False, result['error']
        else:
            ok, reason = page_usable(result['markdown'], result['status_code'])
        meta.append({'url': page['url'], 'scope': page['scope'], 'fetched_at': fetched_at,
                     'status_code': result.get('status_code'), 'title': result.get('title'),
                     'chars': len(result.get('markdown') or ''), 'usable': ok, 'reason': reason,
                     'access': 'ok'})
        if ok:
            captured.append({'url': page['url'], 'fetched_at': fetched_at, 'content': result['markdown'],
                             'format': 'markdown'})
        else:
            failures.append({'url': page['url'], 'stage': 'fetch', 'error': reason})
    manifest = save_snapshot(store, company=org['company'], org_id=org['org_id'],
                             website=org['website'], pages=captured, failures=failures)
    return str(manifest), meta
