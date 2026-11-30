"""Bursa filing capture and offline evidence replay. Never writes canonical data."""
import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup

from .artifacts import atomic_bytes, atomic_json, check_source_content, utc_now
from .local_verification import normalize_person_name

SEARCH_URL = 'https://www.bursamalaysia.com/market_information/announcements/company_announcement'
DISCLOSURE_HOST = 'disclosure.bursamalaysia.com'
EVENT_CATEGORIES = {'change in boardroom', 'change in chief executive officer', 'change in principal officer'}
MAX_PDF_BYTES = 50 * 1024 * 1024


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def normalized(value):
    return re.sub(r'\W+', ' ', str(value)).strip().casefold()


def person_name(value):
    return normalize_person_name(re.sub(r'^(?:mr|mrs|ms|miss|madam)\.?\s+', '', value, flags=re.I))


def official_url(url, host=None):
    p = urlsplit(url)
    if (p.scheme != 'https' or p.hostname not in ({host} if host else {'www.bursamalaysia.com', DISCLOSURE_HOST})
            or p.username or p.password or p.port not in (None, 443)):
        raise ValueError('not an official Bursa HTTPS URL')
    return urldefrag(url)[0]


def source_id(url, key):
    values = parse_qs(urlsplit(official_url(url)).query).get(key, [])
    if len(values) != 1 or not re.fullmatch(r'\d+', values[0]):
        raise ValueError('missing or ambiguous announcement ID')
    return values[0]


def parsed_date(value):
    for fmt in ('%d %b %Y', '%d %B %Y', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError('missing or invalid source date: ' + value)


def validate_query(company, start, end, max_pages):
    if not all(company.get(k) for k in ('org_id', 'stock_code', 'company')):
        raise ValueError('company, stock_code and canonical org_id are required')
    if not re.fullmatch(r'[0-9A-Z]{4,12}', company['stock_code']):
        raise ValueError('stock_code must be an exact Bursa code')
    if date.fromisoformat(start) > date.fromisoformat(end) or not 1 <= max_pages <= 100:
        raise ValueError('invalid date window or page limit (1–100)')


def company_matches(name, company):
    return normalized(name) in {normalized(n) for n in [company['company'], *company.get('aliases', [])]}


def parse_search(html, company, start, end):
    soup = BeautifulSoup(html, 'html.parser')
    info = soup.select_one('#table-announcements_info')
    match = re.fullmatch(r'Showing ([\d,]+) to ([\d,]+) of ([\d,]+) entries', info.get_text(' ', strip=True) if info else '')
    if not match:
        raise ValueError('search incomplete: missing pagination totals')
    first, last, total = [int(x.replace(',', '')) for x in match.groups()]
    rows = []
    for tr in soup.select('#table-announcements tbody tr'):
        cells = tr.find_all('td', recursive=False)
        if len(cells) == 1 and total == 0 and 'No data available' in tr.get_text():
            continue
        if len(cells) != 4:
            raise ValueError('search incomplete: malformed/loading row')
        company_link, detail_link = cells[2].find('a'), cells[3].find('a')
        if not company_link or not detail_link:
            raise ValueError('search row missing company or filing link')
        profile_url = official_url(urljoin(SEARCH_URL, company_link['href']))
        codes = parse_qs(urlsplit(profile_url).query).get('stock_code')
        name = company_link.get_text(' ', strip=True)
        date_copies = cells[1].find_all('div', recursive=False) or [cells[1]]
        dates = {parsed_date(c.get_text(' ', strip=True)) for c in date_copies}
        if len(dates) != 1: raise ValueError('responsive announcement dates disagree')
        when = dates.pop()
        if codes != [company['stock_code']] or not company_matches(name, company) or not start <= when <= end:
            raise ValueError('search result does not match requested company/date window')
        url = official_url(urljoin(SEARCH_URL, detail_link['href']), 'www.bursamalaysia.com')
        if urlsplit(url).path != urlsplit(SEARCH_URL).path + '/announcement_details':
            raise ValueError('unexpected filing URL')
        rows.append({'announcement_id': source_id(url, 'ann_id'), 'url': url, 'company': name,
                     'stock_code': company['stock_code'], 'announcement_date': when,
                     'title': detail_link.get_text(' ', strip=True)})
    if (len({r['announcement_id'] for r in rows}) != len(rows) or len(rows) != last - first + (1 if total else 0)
            or not 0 <= first <= last <= total or (total and first < 1)):
        raise ValueError('search incomplete: duplicate rows or inconsistent totals')
    return {'rows': rows, 'first': first, 'last': last, 'total': total}


def disclosure_url(html, announcement_id):
    frames = []
    for frame in BeautifulSoup(html, 'html.parser').find_all('iframe', src=True):
        url = official_url(urljoin(SEARCH_URL, frame['src']), DISCLOSURE_HOST)
        if urlsplit(url).path != '/FileAccess/viewHtml' or source_id(url, 'e') != announcement_id:
            raise ValueError('filing iframe does not match announcement ID')
        frames.append(url)
    if len(set(frames)) != 1:
        raise ValueError('missing or ambiguous filing iframe')
    return frames[0]


def parse_filing(html, listing):
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(['script', 'style', 'noscript']):
        tag.decompose()
    text = ' '.join(soup.get_text(' ', strip=True).split())
    check_source_content(text)
    fields, duplicates = {}, set()
    for tr in soup.find_all('tr'):
        cells = tr.find_all('td', recursive=False)
        if len(cells) == 2:
            key, value = [' '.join(c.get_text(' ', strip=True).split()) for c in cells]
            if key in fields:
                duplicates.add(key)
            fields[key] = value
    if normalized(fields.get('Company Name', '')) != normalized(listing['company']):
        raise ValueError('filing company does not match search result')
    if parsed_date(fields.get('Date Announced', '')) != listing['announcement_date']:
        raise ValueError('filing announcement date does not match search result')
    attachments = []
    for a in soup.find_all('a', href=True):
        url = urljoin('https://' + DISCLOSURE_HOST, a['href'])
        if '/FileAccess/apbursaweb/download' in urlsplit(url).path:
            official_url(url, DISCLOSURE_HOST)
            if url not in [x['url'] for x in attachments]:
                attachments.append({'url': url, 'label': a.get_text(' ', strip=True)})
    result = {'text': text, 'fields': fields, 'attachments': attachments, 'event': None,
              'reason': 'unsupported announcement category', 'financial_year_end': None}
    if duplicates:
        result['reason'] = 'ambiguous repeated filing fields: ' + ', '.join(sorted(duplicates))
        return result
    title = normalized(listing['title'])
    if title.startswith('annual report'):
        result['reason'] = 'report attachments require person-level extraction and review'
        if fields.get('Annual Report for Financial Year Ended'):
            result['financial_year_end'] = parsed_date(fields['Annual Report for Financial Year Ended'])
        return result
    category = fields.get('Category', '').casefold()
    if category not in EVENT_CATEGORIES or not title.startswith(category):
        return result
    kind = fields.get('Type of change', '').casefold()
    role = fields.get('Designation', '')
    if kind not in ('appointment', 'resignation'):
        result['reason'] = 'unsupported change type: ' + kind
        return result
    if re.search(r'\b(amended|amendment|revised|correction|supersedes)\b', text, re.I):
        result['reason'] = 'amended/corrected announcement requires review'
        return result
    if normalized(role) in ('', 'others', 'other', 'not applicable', 'na'):
        result['reason'] = 'missing or ambiguous designation'
        return result
    try:
        effective = parsed_date(fields.get('Date of change', ''))
    except ValueError as exc:
        result['reason'] = str(exc)
        return result
    if not fields.get('Name'):
        result['reason'] = 'missing person name'
        return result
    result['event'] = {'event_type': kind, 'full_name': fields['Name'], 'role_title': role,
                       'effective_date': effective, 'announcement_date': listing['announcement_date'],
                       'company': listing['company'], 'stock_code': listing['stock_code'],
                       'announcement_id': listing['announcement_id'], 'load_eligible': False}
    result['reason'] = 'source extracted; identity and role review required'
    return result


class EvidenceStore:
    """Content hashes detect corruption; this local capture directory is trusted input."""
    def __init__(self, root):
        self.root = Path(root).resolve()

    def put(self, raw):
        sha = digest(raw); path = self.root/'blobs'/sha
        if path.exists() and path.read_bytes() != raw:
            raise ValueError('evidence blob hash mismatch')
        if not path.exists(): atomic_bytes(path, raw)
        return sha

    def get(self, sha):
        if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha):
            raise ValueError('invalid evidence hash')
        raw = (self.root/'blobs'/sha).read_bytes()
        if digest(raw) != sha: raise ValueError('evidence blob hash mismatch')
        return raw

    def attachment(self, url, label, pdf, pages):
        official_url(url, DISCLOSURE_HOST)
        if not pdf.startswith(b'%PDF-') or len(pdf) > MAX_PDF_BYTES:
            raise ValueError('invalid/oversized PDF attachment')
        if not pages or not any(p.strip() for p in pages):
            raise ValueError('PDF has no extractable text; OCR/review required')
        return {'url': url, 'label': label, 'pdf_sha256': self.put(pdf),
                'text_sha256': self.put(json.dumps(pages, ensure_ascii=False).encode()), 'page_count': len(pages)}

    def save(self, company, listing, url, html, attachments, failures):
        official_url(url, DISCLOSURE_HOST)
        if source_id(url, 'e') != listing['announcement_id'] or not company_matches(listing['company'], company) or listing['stock_code'] != company['stock_code']:
            raise ValueError('filing identity mismatch')
        parsed = parse_filing(html, listing)
        advertised = {a['url'] for a in parsed['attachments']}
        if any(a['url'] not in advertised for a in attachments):
            raise ValueError('attachment not linked by filing')
        manifest = {'schema': 'bursa-camofox-v1', 'fetched_at': utc_now(), 'company': company,
                    'listing': listing, 'url': url, 'html_sha256': self.put(html.encode('utf-8')),
                    'attachments': attachments, 'failures': failures,
                    'status': 'partial' if failures or advertised != {a['url'] for a in attachments} else 'captured'}
        raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode('utf-8')
        path = self.root/'filings'/listing['announcement_id']/(digest(raw)+'.json')
        atomic_bytes(path, raw)
        return path

    def load(self, path):
        path = Path(path).resolve()
        if not path.is_relative_to(self.root/'filings'): raise ValueError('manifest outside Bursa store')
        raw = path.read_bytes()
        if digest(raw) != path.stem: raise ValueError('filing manifest hash mismatch')
        m = json.loads(raw)
        if m['schema'] != 'bursa-camofox-v1': raise ValueError('unsupported Bursa schema')
        official_url(m['url'], DISCLOSURE_HOST)
        if source_id(m['url'], 'e') != m['listing']['announcement_id']: raise ValueError('filing ID mismatch')
        parsed = parse_filing(self.get(m['html_sha256']).decode('utf-8'), m['listing'])
        advertised = {a['url'] for a in parsed['attachments']}
        for a in m['attachments']:
            if a['url'] not in advertised: raise ValueError('unbound attachment')
            pdf = self.get(a['pdf_sha256'])
            pages = json.loads(self.get(a['text_sha256']))
            if not pdf.startswith(b'%PDF-') or len(pdf) > MAX_PDF_BYTES or len(pages) != a['page_count'] or not all(isinstance(p,str) for p in pages):
                raise ValueError('invalid PDF evidence')
        return m

    def complete(self, listing, company):
        for path in sorted((self.root/'filings'/listing['announcement_id']).glob('*.json'), key=lambda p:p.stat().st_mtime, reverse=True):
            m = self.load(path)
            if m['listing'] == listing and m['company'] == company:
                return path if m['status'] == 'captured' else None
        return None

    def candidate(self, path):
        m = self.load(path)
        parsed = parse_filing(self.get(m['html_sha256']).decode('utf-8'), m['listing'])
        if not parsed['event']: return None
        e = parsed['event']
        fact = {**e, 'value': e['effective_date'], 'source_url': m['url'], 'quote': parsed['text'],
                'evidence_manifest': str(Path(path).resolve())}
        return {**m['company'], 'full_name': e['full_name'], 'person_id': None,
                'status': 'requires_identity_and_role_review', 'facts': {e['event_type']: fact}}

    def source(self, url, manifest=None):
        url = urldefrag(official_url(url))[0]
        paths = [Path(manifest)] if manifest else sorted((self.root/'filings').glob('*/*.json'), key=lambda p:p.stat().st_mtime, reverse=True)
        for path in paths:
            m = self.load(path)
            parsed = parse_filing(self.get(m['html_sha256']).decode('utf-8'), m['listing'])
            if url in (m['url'], m['listing']['url']):
                return m, parsed, None
            for a in m['attachments']:
                if url == a['url']:
                    pages = json.loads(self.get(a['text_sha256']))
                    return m, None, pages
            if url in {a['url'] for a in parsed['attachments']}:
                raise ValueError('requested PDF unavailable in latest capture; refresh or explicitly cite an older manifest')
        raise ValueError('no captured Bursa evidence for source URL')


def capture(browser, store, company, start, end, max_pages=10, refresh=False):
    validate_query(company, start, end, max_pages)
    result = {'company': company, 'start': start, 'end': end, 'fetched_at': utc_now(),
              'filings': [], 'candidates': [], 'failures': [], 'searches': [], 'database_writes': 0}
    seen = set()
    for category in ('CI,COCI', 'AR,ARCO'):
        try:
            rows, pages, failures = browser.search(company, start, end, category, max_pages)
            result['searches'].append({'category': category, 'html_sha256': [store.put(p.encode()) for p in pages]})
            result['failures'].extend({'category':category,'error':f} for f in failures)
        except Exception as exc:
            result['failures'].append({'category':category,'error':str(exc)[:300]})
            continue
        for row in rows:
            if row['announcement_id'] in seen: continue
            seen.add(row['announcement_id'])
            if not (normalized(row['title']).startswith('annual report') or any(normalized(row['title']).startswith(c) for c in EVENT_CATEGORIES)):
                continue
            try:
                path = None if refresh else store.complete(row, company)
                if path is None:
                    outer = browser.page(row['url'], 'iframe')
                    if official_url(outer['url']) != row['url']: raise ValueError('unexpected filing redirect')
                    url = disclosure_url(outer['html'], row['announcement_id'])
                    page = browser.page(url, '#main')
                    if official_url(page['url']) != url: raise ValueError('unexpected disclosure redirect')
                    parsed = parse_filing(page['html'], row)
                    attachments, failures = [], []
                    for a in parsed['attachments']:
                        try:
                            raw = browser.pdf(a['url'])
                            pdf_path = store.root/'blobs'/store.put(raw)
                            from .general_reader.annual_report import pages_text
                            text = pages_text(pdf_path, 1, 2000)
                            pages = text.split('\f')
                            if pages and not pages[-1].strip(): pages.pop()
                            attachments.append(store.attachment(a['url'], a['label'], raw, pages))
                        except Exception as exc:
                            failures.append({'url': a['url'], 'error': str(exc)[:300]})
                    if normalized(row['title']).startswith('annual report') and not parsed['attachments']:
                        failures.append({'error':'report filing has no downloadable attachments'})
                    path = store.save(company, row, url, page['html'], attachments, failures)
                m = store.load(path)
                parsed = parse_filing(store.get(m['html_sha256']).decode(), row)
                result['filings'].append({'manifest':str(path), 'status':m['status'], 'reason':parsed['reason']})
                result['failures'].extend(m['failures'])
                candidate = store.candidate(path)
                if candidate: result['candidates'].append(candidate)
            except Exception as exc:
                result['failures'].append({'url':row['url'],'error':str(exc)[:300]})
    result['status'] = 'partial' if result['failures'] else 'captured'
    run_path = store.root/'runs'/uuid4().hex/'capture.json'
    atomic_json(run_path, result)
    atomic_bytes(run_path.with_name('candidates.jsonl'), ''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in result['candidates']).encode())
    return {**result, 'run_path': str(run_path)}
