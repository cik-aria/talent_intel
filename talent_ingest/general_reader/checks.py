"""Deterministic checks on model rows. No fuzzy matching: exact strings or held."""
import re

from ..local_verification import HISTORY_SECTION_HEADING, classify_role_category, strip_honorifics

WINDOW = 600
SECTION_HEADING = re.compile(
    r'^#{1,6}\s+.*\b(board|directors?|management|leadership|team|trustees?|panel|committee|commission|'
    r'pengurusan|lembaga|pengarah|exco)\b', re.I | re.M)


def _positions(content, needle):
    return [m.start() for m in re.finditer(re.escape(needle), content)]


def locate(content, name, title, window=WINDOW):
    """Closest name/title pair on the page, as (start, end) of the span covering both."""
    best = None
    for n in _positions(content, name):
        for t in _positions(content, title):
            gap = max(0, t - (n + len(name))) if t >= n else max(0, n - (t + len(title)))
            if gap <= window and (best is None or gap < best[0]):
                best = (gap, n, t)
    if best is None:
        return None
    _, n, t = best
    return min(n, t), max(n + len(name), t + len(title))


def under_history_heading(content, offset):
    """True when the latest former/past heading above this line comes after the latest current
    section heading. Per-person headings match neither pattern, so they do not reset it."""
    cut = content.rfind('\n', 0, offset) + 1
    history = [m.start() for m in HISTORY_SECTION_HEADING.finditer(content, 0, cut)]
    current = [m.start() for m in SECTION_HEADING.finditer(content, 0, cut)
               if not HISTORY_SECTION_HEADING.match(m.group(0))]
    return bool(history) and (not current or history[-1] > current[-1])


def locate_parts(content, name, title, window=WINDOW):
    """A title the page prints over several lines ("Head of Department" / "Investment
    Services"): every comma-separated part must appear verbatim, in order, after the name,
    each within the window of the previous one."""
    parts = [p.strip() for p in re.split(r',\s*', title) if p.strip()]
    if len(parts) < 2:
        return None
    for n in _positions(content, name):
        pos = n + len(name)
        for part in parts:
            idx = content.find(part, pos)
            if idx < 0 or idx - pos > window:
                break
            pos = idx + len(part)
        else:
            return n, pos
    return None


def _title_candidates(title):
    """The model's title, then the same title without a trailing bracketed note. Both are
    exact strings; the one used must itself be on the page."""
    stripped = re.sub(r'\s*\([^()]*\)\s*$', '', title).strip()
    return [title] + ([stripped] if stripped and stripped != title else [])


VACANT = {'vacant', 'tba', 'to be announced', 'kosong', 'n/a'}
YEAR = re.compile(r'\b(19\d\d|20\d\d)\b')
PAGE_DATE = re.compile(r'(?i)\b(as\s+at|as\s+of|last\s+updated|updated\s+on|sehingga|dikemaskini(?:\s+pada)?)'
                       r'\b[^\n]{0,40}?\b(20\d\d)\b')
SINGLE_SEAT = re.compile(r'(?i)\b(chair(man|person|woman)?|deputy chair\w*|pengerusi|chief [a-z ,&]*officer|'
                         r'ceo|cfo|coo|cio|cto|managing director|president|company secretary)\b')


def page_dated_before(content, cutoff_year):
    """The explicit as-at/updated years printed on the page, if every one is before the cut-off."""
    years = [int(m.group(2)) for m in PAGE_DATE.finditer(content)]
    return years if years and max(years) < cutoff_year else None


def _seat(row, title_key):
    # A seat is a title within one section of one page: a board chairman and an investment
    # panel chairman on the same page are different seats.
    return row.get('source_sha256'), title_key(row.get('section') or ''), title_key(row['title'])


def mark_conflicts(rows):
    """Two different people given the same single-seat title on one page (an older list left
    on the page, or a changeover) cannot both be current: hold both."""
    from .diff import loose_key, person_key, title_key
    holders = {}
    for row in rows:
        if row['status'] == 'accepted' and SINGLE_SEAT.search(row['title']) and not re.search(r'(?i)deputy|head|\bof\b', row['title']):
            holders.setdefault(_seat(row, title_key), set()).add(loose_key(person_key(row['name'])))
    for row in rows:
        if row['status'] == 'accepted' and len(holders.get(_seat(row, title_key), ())) > 1:
            row.update(status='held', reason='two different people listed for the same single-seat title')
    return rows


_FORM_OF_ADDRESS = re.compile(r'^(?:mr|mrs|ms|madam|miss)\b[.\s\u00a0]*', re.I)


def bare_name(name):
    """The name with its leading honorifics removed, keeping the page's own spelling."""
    text, changed = name.replace('\u00a0', ' ').strip(), True
    while changed:
        changed = False
        stripped = _FORM_OF_ADDRESS.sub('', strip_honorifics(text)).strip()
        if stripped and stripped != text:
            text, changed = stripped, True
    return text


SEAT_CLASS = re.compile(r'(?i)\b(permanent|alternate)\s+members?\b')
SEAT_CLASS_HEADINGS = re.compile(r'(?i)(permanent|alternate)\s+members?[\s#*:|-]*(permanent|alternate)\s+members?')


def seat_class_unproven(row, content):
    """A page that prints 'Permanent Members' and 'Alternate Members' headings back to back and
    then one flat list of people does not say who belongs to which, so a model's split is a guess."""
    found = SEAT_CLASS.search(row.get('section') or '')
    if not found:
        return False
    return any(m.group(1).lower() != m.group(2).lower() for m in SEAT_CLASS_HEADINGS.finditer(content))


def check_row(row, content, cutoff_year=None):
    name, title = (row.get('name') or '').strip(), (row.get('title') or '').strip()
    out = {'name': name, 'title': title, 'section': (row.get('section') or '').strip(),
           'section_date': (row.get('section_date') or '').strip()}
    if not name:
        return {**out, 'status': 'held', 'reason': 'empty name'}
    if name.lower().strip(' .') in VACANT:
        return {**out, 'status': 'report_only', 'reason': 'vacant seat'}
    if name not in content:
        # The page prints the honorific differently ("Mr." / "Mr ", a curly apostrophe), so
        # judge the name itself. The bare name must still appear verbatim.
        bare = bare_name(name)
        if bare and bare != name and bare in content and len(bare.split()) >= 2:
            name = out['name'] = bare
        else:
            return {**out, 'status': 'held', 'reason': 'name not on page verbatim'}
    if seat_class_unproven(row, content):
        return {**out, 'status': 'held',
                'reason': 'permanent/alternate grouping is not established by the page text'}
    if row.get('superseded'):
        return {**out, 'status': 'held', 'reason': 'listed only in an older version of the list on the page'}
    dated = [int(y) for y in YEAR.findall(out['section_date'])]
    if cutoff_year and dated and max(dated) < cutoff_year:
        return {**out, 'status': 'held', 'reason': f"section dated {out['section_date']}, before {cutoff_year}"}
    span = None
    for candidate in _title_candidates(title):
        if candidate in content:
            span = locate(content, name, candidate)
            if span:
                out['title'] = candidate
                break
    if span is None:
        span = locate_parts(content, name, title)
    if span is None:
        # The page lists the name but does not print a provable title beside it. That still
        # confirms the person is on the roster page; it cannot evidence a role or a title.
        start = content.index(name)
        if under_history_heading(content, start):
            return {**out, 'status': 'held', 'reason': 'listed under a former/past heading'}
        return {**out, 'status': 'name_only', 'reason': 'title not evidenced beside the name',
                'quote': name, 'quote_start': start, 'quote_end': start + len(name)}
    start, end = span
    if under_history_heading(content, start):
        return {**out, 'status': 'held', 'reason': 'listed under a former/past heading'}
    category = classify_role_category(title)
    if category == 'unspecified':
        category = classify_role_category(out['section'])
    if category in ('committee', 'alternate'):
        return {**out, 'status': 'report_only', 'reason': f'{category} role', 'category': category,
                'quote': content[start:end], 'quote_start': start, 'quote_end': end}
    return {**out, 'status': 'accepted', 'category': category,
            'quote': content[start:end], 'quote_start': start, 'quote_end': end}
