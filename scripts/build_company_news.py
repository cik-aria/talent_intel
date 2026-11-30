"""Latest headlines from each company's OWN newsroom, for the company profile page.

For every organisation with a website this finds the company's news, media or announcements page
(from links on its home page, then a few common paths), reads the dated headlines on it, and keeps
the newest few. Pages go through the same access gate as the leadership scan: robots.txt must allow
the page and a plain request must get a normal 200. A challenged, refused or unreachable page is
recorded as unread and nothing is retried another way. Only the company's own site is read, so no
news site, aggregator or Bursa page is involved.

Output: a JSON file {org_id: {status, page, fetched_at, items: [{title, url, date}]}} that a report job
can publish as a private dataset. Nothing is written to PocketBase.

Usage:
    python scripts/build_company_news.py --orgs orgs.json --out var/company_news.json [--limit 30]
orgs.json is a list of {"org_id", "name", "website"}.
"""
import argparse
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.general_reader import access  # noqa: E402

NEWS_WORD = re.compile(r'news|media|press|announcement|newsroom|latest|corporate-?updates?', re.I)
FALLBACK_PATHS = ['/news', '/newsroom', '/media', '/media-centre', '/press-releases', '/press', '/announcements',
                  '/news-and-media', '/media/press-releases', '/investors/announcements', '/media-and-news']
GENERIC = re.compile(r'^(read more|learn more|more|view all|see all|click here|download|view more|details|next|previous|home|menu|search|subscribe)\W*$', re.I)
MONTHS = {m: i + 1 for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}
DATE_PATTERNS = [
    (re.compile(r'\b(\d{4})-(\d{2})-(\d{2})\b'), lambda m: (int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+([A-Za-z]{3,9})\.?,?[\s\-/]+(\d{4})\b'), lambda m: (int(m[3]), MONTHS.get(m[2][:3].lower()), int(m[1]))),
    (re.compile(r'\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b'), lambda m: (int(m[3]), MONTHS.get(m[1][:3].lower()), int(m[2]))),
    (re.compile(r'\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b'), lambda m: (int(m[3]), int(m[2]), int(m[1]))),
]


def parse_date(text):
    for pattern, build in DATE_PATTERNS:
        for m in pattern.finditer(text or ''):
            try:
                y, mo, d = build(m)
                if mo and 2000 <= y <= date.today().year + 1:
                    return date(y, mo, d)
            except (ValueError, TypeError):
                continue
    return None


def candidates(html, base):
    soup = BeautifulSoup(html, 'lxml')
    host = urlsplit(base).netloc.replace('www.', '')
    found = []
    for a in soup.find_all('a', href=True):
        href = urljoin(base, a['href'])
        parts = urlsplit(href)
        if parts.scheme not in ('http', 'https') or parts.netloc.replace('www.', '') != host:
            continue
        text = a.get_text(' ', strip=True)
        if (NEWS_WORD.search(text) and len(text) < 40) or NEWS_WORD.search(parts.path):
            path = parts.path.lower()
            score = (3 if re.search(r'news|press|announce', path) else 1) + (1 if len(parts.path.strip('/').split('/')) <= 2 else 0)
            found.append((score, href.split('#')[0]))
    seen, out = set(), []
    for _, url in sorted(found, key=lambda x: -x[0]):
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out[:3]


def fix_text(text):
    """Pages served without a charset are decoded as Latin-1 and arrive as 'â€™'; put the UTF-8 back."""
    if re.search('[ÂÃâ][-¿€™œž‘-”]', text or ''):
        try:
            return text.encode('cp1252').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text
    return text


def headlines(html, base):
    soup = BeautifulSoup(html, 'lxml')
    for tag in soup(['script', 'style', 'nav', 'footer', 'header']):
        tag.decompose()
    items, seen = [], set()
    for a in soup.find_all('a', href=True):
        title = a.get_text(' ', strip=True)
        container = a
        if GENERIC.match(title) or len(title) < 20:
            head = None
            for up in (a.parent, a.parent.parent if a.parent else None):
                head = up.find(['h1', 'h2', 'h3', 'h4', 'h5']) if up else None
                if head:
                    break
            title = head.get_text(' ', strip=True) if head else ''
        if not (20 <= len(title) <= 240) or GENERIC.match(title):
            continue
        when = None
        for node in [a] + list(a.parents)[:4]:
            t = node.find('time')
            when = parse_date(t.get('datetime', '') or t.get_text(' ')) if t else None
            when = when or parse_date(node.get_text(' ', strip=True)[:400] if node is not a else title)
            if when:
                break
        if when is None:
            continue
        url = urljoin(base, a['href']).split('#')[0]
        key = (title.lower(), url)
        if key in seen:
            continue
        seen.add(key)
        items.append({'title': re.sub(r'\s+', ' ', fix_text(title)), 'url': url, 'date': when.isoformat()})
    items.sort(key=lambda i: i['date'], reverse=True)
    return items[:5]


def fetch(gate, url):
    check = gate.check(url)
    if not check['allowed']:
        return None, check['reason']
    try:
        response, body = access._get(url)
    except Exception as exc:  # noqa: BLE001 - one unreachable page is a result, not a crash
        return None, f'fetch failed: {type(exc).__name__}'
    return body, 'ok'


def scan(gate, org):
    base = org['website']
    result = {'status': 'no_newsroom_found', 'page': '', 'items': [], 'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    home, why = fetch(gate, base)
    if home is None:
        result['status'] = 'unread: ' + why
        return result
    urls = candidates(home, base) + [urljoin(base.rstrip('/') + '/', p.lstrip('/')) for p in FALLBACK_PATHS[:4]]
    tried = set()
    for url in urls:
        if url in tried or len(tried) >= 5:
            continue
        tried.add(url)
        body, why = fetch(gate, url)
        if body is None:
            continue
        items = headlines(body, url)
        if items:
            return {**result, 'status': 'ok', 'page': url, 'items': items}
        if result['status'] == 'no_newsroom_found':
            result['page'] = ''
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--orgs', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--limit', type=int, default=0)
    args = ap.parse_args(argv)
    orgs = [o for o in json.loads(args.orgs.read_text(encoding='utf-8')) if (o.get('website') or '').startswith('http')]
    if args.limit:
        orgs = orgs[:args.limit]
    gate = access.Gate()
    out = json.loads(args.out.read_text(encoding='utf-8')) if args.out.exists() else {}   # resume after an interruption
    for n, org in enumerate(orgs, 1):
        if org['org_id'] in out:
            continue
        out[org['org_id']] = {'name': org['name'], **scan(gate, org)}
        r = out[org['org_id']]
        print(f"{n}/{len(orgs)} {org['name'][:38]:38} {r['status'][:32]:32} {len(r['items'])} items", flush=True)
        args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    ok = sum(1 for r in out.values() if r['status'] == 'ok')
    print(f'{ok} of {len(out)} companies have headlines')


if __name__ == '__main__':
    main()
