"""The list of sources Talent Intel pulls from, and the receipts of when each was last pulled.

Rows live in the PocketBase collection `data_sources`. The browser page only lists, adds and
disables rows through the admin-checked routes in pb_hooks/talent_sources_lib.js. Pullers and
these helpers write through the PocketBase superuser, so the dates come from the code that
actually fetched, never from a person typing a date.
"""
import glob
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

COLLECTION = 'data_sources'
KINDS = ('company_page', 'bursa', 'annual_report', 'news', 'regulator', 'registry', 'other')
SCOPES = ('board', 'management', 'both')
MAX_URL = 500
# Same refusals as the browser routes: nothing that points back at a private network.
PRIVATE_HOST = re.compile(r'(^|\.)(localhost|local|internal|lan|home|corp)$', re.I)

# Sites the code fetches from, each with the module that fetches it. Nothing is listed that
# no code pulls. kind says what the pull is for; puller names the code, so a person adding a
# row of a kind no code reads can see that nothing will fetch it yet.
FEEDS = (
    {'name': 'Bursa Malaysia company announcements', 'kind': 'bursa',
     'url': 'https://www.bursamalaysia.com/market_information/announcements/company_announcement',
     'puller': 'talent_ingest/bursa.py, talent_ingest/camofox_bursa.py',
     'notes': 'Personnel, committee, secretary and annual-report filings for listed companies.'},
    {'name': 'Bank Negara Malaysia board of directors', 'kind': 'regulator',
     'url': 'https://www.bnm.gov.my/governance/bod', 'puller': 'talent_ingest/certified_bnm.py',
     'notes': 'Certified adapter for the BNM board page.'},
    {'name': 'Ministry of Finance departments and agencies', 'kind': 'registry',
     'url': 'https://www.mof.gov.my/portal/en/profile/departments-agencies',
     'puller': 'talent_ingest/mof_directory.py', 'notes': 'MOF directory of departments and agencies.'},
    {'name': 'Google News RSS search', 'kind': 'news', 'url': 'https://news.google.com/rss/search',
     'puller': 'scripts/news_check.py', 'notes': 'One query per organisation for the company news report.'},
    {'name': 'Wikidata', 'kind': 'registry', 'url': 'https://www.wikidata.org/w/api.php',
     'puller': 'scripts/fetch_photos.py', 'notes': 'Public photo and identifier lookups.'},
)

# Sources a person asked to have on the list. No code fetches them yet, so puller stays empty and
# the page shows "Not recorded" until a pull writes a receipt.
ADDED_BY_HAND = (
    {'name': 'Example Source', 'kind': 'other', 'url': 'https://example.org/', 'added_by': 'admin',
     'notes': "A window into Malaysia's largest boardrooms. Added 30 Nov 2026."},
)


def canonical_url(value):
    """The key two spellings of one address share, or a ValueError saying why it is refused.

    http and https are the same page, host case does not matter, the fragment and a trailing
    slash are dropped, and the query is kept. pb_hooks/talent_sources_lib.js applies the same rules.
    """
    text = (value or '').strip()
    if not text or len(text) > MAX_URL or re.search(r'\s', text):
        raise ValueError('Enter a web address of up to %d characters with no spaces.' % MAX_URL)
    parts = urlsplit(text)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('The address must start with http:// or https://.')
    if parts.username or parts.password:
        raise ValueError('The address must not carry a login.')
    host = parts.hostname.lower().rstrip('.')
    if PRIVATE_HOST.search(host) or '.' not in host or re.fullmatch(r'[\d.]+|[\da-f:]+', host):
        raise ValueError('Use a public website name, not an internal or numeric address.')
    port = ':%d' % parts.port if parts.port and parts.port not in (80, 443) else ''
    path = re.sub(r'/+$', '', parts.path)
    return host + port + path + ('?' + parts.query if parts.query else '')


def iso(value):
    """UTC timestamp in PocketBase's date format from a captured ISO time, or ''."""
    text = (value or '').strip()
    if not text:
        return ''
    when = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.000Z')


def seed_rows(leadership_pages, organisations):
    """Rows for every company page the general reader reads, then the fixed feeds.

    A page is read from config/leadership_pages.json when the organisation has an entry there
    (a dict with pages, or a bare list of pages); otherwise from the organisation's own
    leadership_url, the same order the general reader used before this list existed. A page that
    appears twice keeps its first entry.
    """
    by_org = {o.get('org_id'): o for o in organisations if o.get('org_id')}
    rows, seen = [], set()

    def add(row):
        key = canonical_url(row['url'])
        if key in seen:
            return
        seen.add(key)
        rows.append({'url_key': key, 'active': True, 'org_id': '', 'scope': '', 'exclude_sections': [],
                     'notes': '', 'puller': '', 'added_by': 'seed', **row})

    def add_pages(org_id, pages, exclude):
        org = by_org.get(org_id) or {}
        label = org.get('name') or org.get('full_name') or org_id
        for page in pages:
            if page.get('url'):
                scope = page.get('scope') if page.get('scope') in SCOPES else 'both'
                add({'name': label, 'url': page['url'].strip(), 'kind': 'company_page',
                     'org_id': org_id, 'scope': scope, 'exclude_sections': list(exclude),
                     'puller': 'talent_ingest/general_reader'})

    configured = {k: v for k, v in leadership_pages.items() if not k.startswith('_')}
    for org_id, entry in configured.items():
        if isinstance(entry, dict):
            add_pages(org_id, entry.get('pages') or [], entry.get('exclude_sections') or [])
        elif entry:
            add_pages(org_id, entry, [])
    for org_id, org in by_org.items():
        if org_id in configured:
            continue
        urls = [u.strip() for u in re.split(r'[|\r\n]+', org.get('leadership_url') or '') if u.strip()]
        add_pages(org_id, [{'url': u, 'scope': 'both'} for u in urls], [])
    for feed in FEEDS:
        add(dict(feed))
    for source in ADDED_BY_HAND:
        add(dict(source))
    return rows


def receipts_from_runs(root):
    """Latest real fetch of each page, read from every saved general_reader run folder under root/var.

    Returns {url_key: {'attempt': iso, 'success': iso or '', 'status': text}}. A page that was
    reached and read counts as a pull; a page the access gate or the site refused is an attempt
    with its reason, so the list can show that a page is listed but cannot be pulled.
    """
    return _receipts(glob.glob(str(Path(root) / 'var' / 'general_reader*' / '**' / 'checks' / '*.json'), recursive=True))


def receipts_from_runs_in(run_dir):
    """The same receipts, from one run folder."""
    return _receipts(glob.glob(str(Path(run_dir) / 'checks' / '*.json')))


def _receipts(paths):
    out = {}
    for path in paths:
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        for capture in data.get('capture', []) if isinstance(data, dict) else []:
            try:
                key, when = canonical_url(capture.get('url')), iso(capture.get('fetched_at'))
            except ValueError:
                continue
            if not when:
                continue
            ok = bool(capture.get('usable')) and capture.get('access') in (None, 'ok')
            item = out.setdefault(key, {'attempt': '', 'success': '', 'status': ''})
            if when > item['attempt']:
                item['attempt'] = when
                item['status'] = 'ok' if ok else ('blocked: ' + str(capture.get('reason') or capture.get('access') or 'unknown'))[:200]
            if ok and when > item['success']:
                item['success'] = when
    return out


def apply_receipts(rows, receipts):
    """Copy receipts onto seed rows; rows with no receipt keep empty dates (shown as not recorded)."""
    for row in rows:
        found = receipts.get(row['url_key'])
        if found:
            row.update(last_attempt_at=found['attempt'], last_pull_at=found['success'], last_pull_status=found['status'])
    return rows


def record_pull(client, url, *, ok, status='', at=None):
    """Write one pull receipt for a listed source. Returns False when the URL is not listed.

    client is a talent_ingest.pocketbase.Client with the superuser token. Only the three receipt
    fields are written; the address, scope and active flag stay as the admins set them.
    """
    import requests
    key = canonical_url(url)
    when = iso(at) if at else datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.000Z')
    headers = {'Authorization': client.token}
    found = requests.get(client.url + '/api/collections/%s/records' % COLLECTION, headers=headers, timeout=30,
                         params={'perPage': 1, 'filter': 'url_key = "%s"' % key.replace('\\', '\\\\').replace('"', '\\"')})
    found.raise_for_status()
    items = found.json().get('items') or []
    if not items:
        return False
    body = {'last_attempt_at': when, 'last_pull_status': ('ok' if ok else 'blocked: ' + status)[:200]}
    if ok:
        body['last_pull_at'] = when
    requests.patch(client.url + '/api/collections/%s/records/%s' % (COLLECTION, items[0]['id']), headers=headers,
                   json=body, timeout=30).raise_for_status()
    return True


def active_company_pages(rows):
    """{org_id: {'pages': [...], 'exclude_sections': [...]}} in the shape leadership_pages.json used."""
    out = {}
    for row in rows:
        if row.get('kind') != 'company_page' or not row.get('active') or not row.get('org_id'):
            continue
        entry = out.setdefault(row['org_id'], {'pages': [], 'exclude_sections': []})
        entry['pages'].append({'url': row['url'], 'scope': row.get('scope') or 'both'})
        for section in row.get('exclude_sections') or []:
            if section not in entry['exclude_sections']:
                entry['exclude_sections'].append(section)
    return out


def collection_definition():
    """The one collection to create. Rules stay null: only the hook routes and the superuser touch it."""
    def text(name):
        return {'name': name, 'type': 'text', 'required': False, 'options': {'min': None, 'max': None, 'pattern': ''}}
    return {
        'name': COLLECTION, 'type': 'base',
        'schema': [
            text('name'), text('url'), text('url_key'),
            {'name': 'kind', 'type': 'select', 'required': True, 'options': {'maxSelect': 1, 'values': list(KINDS)}},
            text('org_id'), text('scope'), text('puller'), text('notes'),
            {'name': 'exclude_sections', 'type': 'json', 'required': False, 'options': {'maxSize': 20000}},
            {'name': 'active', 'type': 'bool', 'required': False, 'options': {}},
            text('added_by'), text('disabled_by'),
            {'name': 'last_pull_at', 'type': 'date', 'required': False, 'options': {'min': '', 'max': ''}},
            {'name': 'last_attempt_at', 'type': 'date', 'required': False, 'options': {'min': '', 'max': ''}},
            text('last_pull_status'),
        ],
        'indexes': ['CREATE UNIQUE INDEX idx_data_sources_url_key ON data_sources (url_key) WHERE url_key != \'\''],
        'listRule': None, 'viewRule': None, 'createRule': None, 'updateRule': None, 'deleteRule': None,
    }


def create_collection(request):
    """Create the collection only if it is absent. request(method, path, body=None) -> dict."""
    try:
        request('GET', '/api/collections/' + COLLECTION)
        return False
    except Exception as error:
        if '404' not in str(error) and 'not found' not in str(error).lower():
            raise
    request('POST', '/api/collections', collection_definition())
    return True


def seed_collection(request, rows):
    """Insert rows whose url_key is not listed yet; existing rows are never touched. Returns the count added."""
    existing, page = set(), 1
    while True:
        batch = request('GET', '/api/collections/%s/records?perPage=500&page=%d' % (COLLECTION, page))
        existing.update(item['url_key'] for item in batch['items'])
        if page >= batch['totalPages']:
            break
        page += 1
    added = 0
    for row in rows:
        if row['url_key'] in existing:
            continue
        body = {k: v for k, v in row.items() if v not in ('', None) or k in ('org_id', 'scope', 'notes', 'puller')}
        request('POST', '/api/collections/%s/records' % COLLECTION, body)
        added += 1
    return added


def fetch_rows(client):
    """Every row of the collection, or None when the collection does not exist yet (HTTP 404)."""
    rows, page = [], 1
    while True:
        try:
            data = client.get_json('/api/collections/%s/records' % COLLECTION, {'page': page, 'perPage': 500, 'sort': 'id'})
        except RuntimeError as error:
            if 'HTTP 404' in str(error):
                return None
            raise
        rows.extend(data['items'])
        if page >= data['totalPages']:
            return rows
        page += 1


def reader_config(root, client=None):
    """What the general reader should read: (config shaped like leadership_pages.json, where it came from).

    The data_sources list is used when it exists, even when a company has no active page left, so
    a removed page is not read again. Before the collection exists the old JSON file is used.
    """
    try:
        if client is None:
            from .pocketbase import Client
            client = Client.from_env()
        rows = fetch_rows(client)
    except Exception as error:
        rows, reason = None, str(error)
    else:
        reason = 'collection data_sources not created yet'
    if rows is None:
        path = Path(root) / 'config' / 'leadership_pages.json'
        legacy = {k: v for k, v in json.loads(path.read_text(encoding='utf-8')).items() if not k.startswith('_')}
        return legacy, 'config/leadership_pages.json (' + reason + ')'
    return active_company_pages(rows), 'data_sources'
