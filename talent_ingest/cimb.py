"""CIMB Group's declared public leadership feed; deliberately organisation-specific."""
from html.parser import HTMLParser
import json
from urllib.parse import urlsplit
from .artifacts import save_snapshot, utc_now

PAGE = 'https://www.cimb.com/en/who-we-are/leadership.html'
PREFIX = '/en/who-we-are/leadership/'
SECTIONS = (('board-of-directors', 'cimb-group', 'board'),
            ('senior-management-team', 'senior-management-team', 'management'))


def official_url(url, prefix=PREFIX):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'www.cimb.com'
            or not parsed.path.startswith(prefix) or parsed.query or parsed.fragment
            or '..' in parsed.path or '%' in parsed.path):
        raise ValueError('unexpected CIMB source URL')
    return url


def discover_endpoint(html):
    class ListingParser(HTMLParser):
        def __init__(self):
            super().__init__(); self.urls = []
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get('data-component') == 'director-listing':
                self.urls.append(attrs.get('data-service-url', ''))
    parser = ListingParser(); parser.feed(html)
    if len(parser.urls) != 1:
        raise ValueError('expected exactly one declared CIMB director endpoint')
    return official_url(parser.urls[0], PREFIX + '_jcr_content/')


def select_rows(data):
    if not isinstance(data, list):
        raise ValueError('invalid CIMB feed schema')
    rows = []
    for section_id, group_id, section in SECTIONS:
        matches = [item for item in data if isinstance(item, dict) and item.get('value') == section_id]
        if len(matches) != 1 or not isinstance(matches[0].get('list'), list):
            raise ValueError('missing or ambiguous CIMB section: ' + section)
        groups = [g for g in matches[0]['list'] if isinstance(g, dict) and g.get('value') == group_id]
        if len(groups) != 1 or not isinstance(groups[0].get('directors'), list) or not groups[0]['directors']:
            raise ValueError('missing or empty CIMB group: ' + group_id)
        seen = set()
        for person in groups[0]['directors']:
            if not isinstance(person, dict) or any(not isinstance(person.get(k), str) or not person[k].strip()
                                                   for k in ('title', 'label', 'path')):
                raise ValueError('invalid CIMB person fields')
            url = official_url(person['path'], PREFIX + section_id + '/' + group_id + '/')
            if url in seen:
                raise ValueError('duplicate CIMB profile in section')
            seen.add(url)
            rows.append({'full_name': person['title'].strip(), 'position': person['label'].strip(),
                         'section': section, 'profile_url': url})
    return rows


def capture(root, company, org_id):
    import requests
    if org_id != 'ORG00417':
        raise ValueError('CIMB adapter requires ORG00417')
    raw_pages = []
    def retrieve(url):
        response = requests.get(url, timeout=45, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f'CIMB source HTTP {response.status_code}; redirects are not followed')
        if len(response.content) > 2_000_000:
            raise ValueError('CIMB response exceeds size limit')
        content = response.content.decode('utf-8')
        raw_pages.append({'url': url, 'content': content, 'fetched_at': utc_now()})
        return content
    try:
        html = retrieve(PAGE)
        endpoint = discover_endpoint(html)
        content = retrieve(endpoint)
    except Exception as exc:
        manifest = save_snapshot(root, company=company, org_id=org_id, website=PAGE,
                                 pages=raw_pages, failures=[{'stage': 'capture', 'error': str(exc)}])
        raise ValueError(f'CIMB capture failed; raw manifest: {manifest}: {exc}') from exc
    raw_manifest = save_snapshot(root, company=company, org_id=org_id, website=PAGE,
                                 pages=raw_pages, failures=[])
    try:
        rows = select_rows(json.loads(content))
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError(f'CIMB schema/coverage failed; raw manifest: {raw_manifest}: {exc}') from exc
    pages = []
    for _, _, section in SECTIONS:
        # JSON is a lossless, deterministic representation; no model is needed to select rows.
        selected = [r for r in rows if r['section'] == section]
        document = {'adapter': 'cimb-leadership-v1', 'org_id': org_id, 'section': section,
                    'source_url': endpoint, 'raw_manifest': str(raw_manifest), 'rows': selected}
        pages.append({'url': endpoint + '#' + section, 'content': json.dumps(document, ensure_ascii=False, indent=2),
                      'fetched_at': raw_pages[-1]['fetched_at']})
    return {'pages': pages, 'raw_manifest': str(raw_manifest), 'rows': rows, 'endpoint': endpoint}


def audit_roster(roster, pages):
    """Require one-to-one preservation of selected source names, roles and sections.

    Deliberately conservative: equivalent paraphrases and name aliases need review.
    This verifies extraction fidelity, not the real-world truth of the website.
    """
    import re
    import unicodedata
    def norm(value):
        return ' '.join(re.sub(r'[^\w]+', ' ', unicodedata.normalize('NFKC', value).casefold()).split())
    expected = []
    for page in pages:
        try:
            document = json.loads(page['content'])
        except (ValueError, TypeError):
            continue
        if isinstance(document, dict) and document.get('adapter') == 'cimb-leadership-v1':
            expected.extend(document['rows'])
    if not expected:
        return []
    issues, matched = [], set()
    for row in roster:
        names = {norm(row.get('honorifics', '') + ' ' + row['full_name'])}
        candidates = [i for i, source in enumerate(expected)
                      if source['section'] == row['section'] and norm(source['full_name']) in names]
        if len(candidates) != 1:
            issues.append('unmatched source row: ' + row['section'] + ': ' + row['full_name'])
            continue
        index = candidates[0]
        if index in matched:
            issues.append('duplicate source row: ' + row['full_name'])
        matched.add(index)
        source_role = norm(expected[index]['position'])
        if expected[index]['section'] == 'board' and 'independent' in source_role.split():
            independence = 'non independent' not in source_role
            if row.get('is_independent') is not independence:
                issues.append('independence differs from source: ' + row['full_name'])
        if norm(expected[index]['position']) != norm(row['position']):
            issues.append('position differs from source: ' + row['full_name'])
    for index, row in enumerate(expected):
        if index not in matched:
            issues.append('missing source row: ' + row['section'] + ': ' + row['full_name'])
    return issues
