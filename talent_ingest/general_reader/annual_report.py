"""Latest annual report as a source, for companies whose web pages do not cover board or management.

Each report goes through the access gate, is downloaded with the same plain, self-identified
request, and only the pages holding the board, management and corporate-information sections
are turned into text. That text is read like a captured page: model extraction, then the exact
text checks and the database diff, limited to the scope the web pages were missing.
"""
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from .access import USER_AGENT, _session

MAX_BYTES = 150_000_000
PDFTOTEXT = shutil.which('pdftotext') or 'C:/Program Files/Git/mingw64/bin/pdftotext.exe'
ROSTER_WORDS = re.compile(r'(?i)\b(directors?|chairman|chairperson|chief|officers?|president|pengarah|pengerusi|ketua|trustees?)\b')
SECTIONS_FOR_NEED = {'board': ('board', 'corporate_information'),
                     'management': ('management',),
                     'board_and_management': ('board', 'management', 'corporate_information')}
SCOPE_OF_SECTION = {'board': 'board', 'corporate_information': 'board', 'management': 'management'}
CURRENT_FY = re.compile(r'FY\s*20(2[5-9])')


def page_range(value):
    """'22-29' or '4' -> (22, 29) / (4, 4); anything else -> None."""
    m = re.fullmatch(r'\s*(\d+)\s*(?:[-–]\s*(\d+))?\s*', str(value or ''))
    if not m:
        return None
    first, last = int(m.group(1)), int(m.group(2) or m.group(1))
    return (first, last) if 0 < first <= last else None


def report_is_current(entry, link):
    """The user's cut-off is the current year: a report published in 2026, or a FY2025+ report."""
    dated = (entry.get('report_date') or '') + ' ' + (entry.get('as_at') or '')
    if '2026' in dated:
        return True
    return bool(CURRENT_FY.search(link.get('financial_year') or ''))


def download(url, gate, cache_dir):
    """Plain download after the access gate allows it; cached by URL."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / (hashlib.sha1(url.encode()).hexdigest()[:16] + '.pdf')
    if path.exists() and path.stat().st_size:
        return path, None
    access = gate.check(url)
    if not access['allowed']:
        return None, f"access gate: {access['reason']}"
    response = _session.get(url, headers={'User-Agent': USER_AGENT}, timeout=300, stream=True)
    raw = b''
    for chunk in response.iter_content(1 << 20):
        raw += chunk
        if len(raw) > MAX_BYTES:
            return None, 'report larger than 150 MB'
    if response.status_code != 200 or not raw.startswith(b'%PDF'):
        return None, f'not a PDF (HTTP {response.status_code})'
    path.write_bytes(raw)
    return path, None


def pages_text(pdf, first, last):
    out = subprocess.run([PDFTOTEXT, '-f', str(first), '-l', str(last), '-enc', 'UTF-8', str(pdf), '-'],
                         capture_output=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode(errors='replace')[:200])
    return out.stdout.decode('utf-8', errors='replace')


def section_pages(entry, need):
    """[(section, scope, first, last)] for the sections this company needs; unusable ranges are skipped."""
    wanted = []
    for section in SECTIONS_FOR_NEED.get(need, ()):
        rng = page_range((entry.get(section) or {}).get('pdf_pages'))
        if rng:
            wanted.append((section, SCOPE_OF_SECTION[section], *rng))
    return wanted


def capture_report(entry, link, need, gate, cache_dir):
    """Return (pages, capture_meta). pages are {'url','scope','section','content'} for sections with roster text."""
    url = entry.get('pdf_url') or entry.get('report_url')
    meta = {'url': url, 'need': need, 'usable': False, 'reason': None, 'sections': []}
    if not url or any(str((entry.get(s) or {}).get('pdf_pages') or '').startswith('http') for s in SCOPE_OF_SECTION):
        meta['reason'] = 'interactive HTML report; only PDF reports are read'
        return [], meta
    if not report_is_current(entry, link):
        meta['reason'] = f"report not current: {link.get('financial_year') or 'unknown year'}"
        return [], meta
    wanted = section_pages(entry, need)
    if not wanted:
        meta['reason'] = 'no page range for the needed sections'
        return [], meta
    pdf, error = download(url, gate, cache_dir)
    if error:
        meta['reason'] = error
        return [], meta
    pages = []
    for section, scope, first, last in wanted:
        try:
            text = pages_text(pdf, first, last)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            meta['sections'].append({'section': section, 'pages': f'{first}-{last}', 'usable': False, 'reason': str(exc)[:120]})
            continue
        ok = len(text) > 400 and bool(ROSTER_WORDS.search(text))
        meta['sections'].append({'section': section, 'pages': f'{first}-{last}', 'chars': len(text), 'usable': ok,
                                 'reason': None if ok else 'no roster text on those pages'})
        if ok:
            pages.append({'url': f'{url}#page={first}-{last}', 'scope': scope, 'section': section, 'content': text})
    meta['usable'] = bool(pages)
    meta['reason'] = None if pages else 'none of the section pages hold roster text'
    return pages, meta
