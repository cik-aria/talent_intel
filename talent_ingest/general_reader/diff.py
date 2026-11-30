"""Compare checked page rows with the database's current roster for one company.

Identity is exact after normalisation, never fuzzy: a name must normalise to the same key as
exactly one person. Missing from the page is reported, never treated as a departure. Nothing
in the database counts as current unless a page fetched in the current month confirms it.
"""
import re
import unicodedata

from ..identity import normalize as base_normalize
from ..local_verification import fold_apostrophes, strip_honorifics

# Leading forms of address and ranks that local_verification.HONORIFICS does not cover.
EXTRA_PREFIXES = sorted([
    'ybrs', 'yb senator', 'yb', 'senator', 'yang mulia', 'ym',
    'general', 'lieutenant general', 'lt gen', 'major general', 'brigadier general',
    'admiral', 'vice admiral', 'rear admiral', 'first admiral', 'air marshal', 'lieutenant colonel',
    'colonel', 'ts', 'sr', 'ar', 'ca', 'mr', 'mrs', 'ms', 'madam', 'en', 'pn', 'tn', 'dr', 'prof', 'ir',
], key=len, reverse=True)
TRAILING = re.compile(r'\s*\((?:retired|rtd|bersara|b)\)\s*$|,.*$', re.I)
SERVICE_SUFFIX = {'rmaf', 'rmn', 'tudm', 'tldm', 'tdm', 'rtd', 'retired'}
LOOSE_DROP = {'bin', 'binti', 'bte', 'bt', 'haji', 'hj', 'hajah', 'hjh'}
ACTIVE = ('active', 'ongoing')

# Malay -> English for the words that make up board and management titles.
TITLE_WORDS = {
    'pengerusi': 'chairman', 'timbalan': 'deputy', 'anggota': 'member', 'ahli': 'member',
    'lembaga': 'board', 'pengarah': 'director', 'urusan': 'managing', 'kumpulan': 'group',
    'ketua': 'chief', 'pegawai': 'officer', 'eksekutif': 'executive', 'kewangan': 'financial',
    'pelaburan': 'investment', 'operasi': 'operating', 'setiausaha': 'secretary', 'wakil': 'representative',
    'kanan': 'senior', 'members': 'member', 'directors': 'director', 'operations': 'operating',
    'chairperson': 'chairman', 'chairwoman': 'chairman', 'dan': 'and',
}
GENERIC_TITLES = {'member', 'board member', 'director', 'board of director', 'board of directors',
                  'board of trustees', 'trustee'}


def person_key(name):
    text = ''.join(ch for ch in str(name) if unicodedata.category(ch) != 'Cf')
    text = TRAILING.sub('', fold_apostrophes(text).strip())
    changed = True
    while changed:
        changed = False
        text = strip_honorifics(text)
        lowered = text.lower()
        for token in EXTRA_PREFIXES:
            if lowered.startswith(token) and (len(text) == len(token) or not text[len(token)].isalnum()):
                text = text[len(token):].strip(" .,'")
                changed = True
                break
    tokens = base_normalize(text).split()
    while tokens and tokens[-1] in SERVICE_SUFFIX:
        tokens.pop()
    return ' '.join(tokens)


def loose_key(key):
    return ' '.join(t for t in key.split() if t not in LOOSE_DROP)


def build_index(people):
    exact, loose = {}, {}
    for person in people:
        forms = {person_key(person.get('full_name', ''))}
        if person.get('honorifics'):
            forms.add(person_key(f"{person['honorifics']} {person['full_name']}"))
        for form in filter(None, forms):
            exact.setdefault(form, set()).add(person['id'])
            loose.setdefault(loose_key(form), set()).add(person['id'])
    return exact, loose


def match(name, exact, loose):
    key = person_key(name)
    ids = exact.get(key, set())
    if not ids:
        ids = loose.get(loose_key(key), set())
    if len(ids) == 1:
        return 'matched', next(iter(ids))
    return ('ambiguous', sorted(ids)) if ids else ('none', None)


def title_key(value):
    tokens = base_normalize(fold_apostrophes(value or '').replace('&', ' and ')).split()
    return ' '.join(TITLE_WORDS.get(t, t) for t in tokens)


def titles_equivalent(page_title, db_title):
    """Same title after normalisation and Malay/English word mapping, or the page title given
    inside a bilingual database title such as 'Ketua Pegawai Pelaburan (Chief Investment Officer)'."""
    page, db = title_key(page_title), title_key(db_title)
    if not page:
        return False
    # Malay titles put the noun first ("Pengarah Urusan Kumpulan"), so compare word sets too.
    return page == db or f' {page} ' in f' {db} ' or sorted(page.split()) == sorted(db.split())


def org_text_matches(organization, org_names):
    """A role whose org_id is blank but whose organisation text names this company."""
    text = f' {base_normalize(organization or "")} '
    for name in filter(None, (base_normalize(n) for n in org_names if n)):
        if text.strip() == name or (len(name) >= 10 and f' {name} ' in text):
            return True
    return False


def company_roles(person, org_id, org_names, current_only=True):
    roles = [r for r in person.get('roles') or [] if r.get('org_id') == org_id
             or (not r.get('org_id') and org_text_matches(r.get('organization'), org_names))]
    if current_only:
        roles = [r for r in roles if r.get('is_current') is True and r.get('status') in ACTIVE]
    return roles


def _role_scope(role):
    category = role.get('role_category')
    return 'board' if category == 'board' else 'management' if category == 'executive' else 'other'


BUCKETS = ('unchanged', 'confirmed_present', 'title_change', 'new_appointment', 'held_role_unverified',
           'new_person', 'ambiguous', 'not_on_page', 'outside_page_scope')


def diff_company(org_id, org_names, checked_rows, people_by_id, index, captured_scopes):
    exact, loose = index
    buckets = {k: [] for k in BUCKETS}
    seen, rows_seen = set(), set()
    for row in checked_rows:
        if row['status'] == 'report_only':
            # A committee listing still proves the person is on the current page.
            outcome, ref = match(row['name'], exact, loose)
            seen.update([ref] if outcome == 'matched' else ref or [])
            continue
        if row['status'] not in ('accepted', 'name_only'):
            continue
        row_key = (person_key(row['name']), title_key(row['title']))
        if row_key in rows_seen:  # same person and title on a second page of the same company
            continue
        rows_seen.add(row_key)
        title_proven = row['status'] == 'accepted'
        outcome, ref = match(row['name'], exact, loose)
        entry = {'name': row['name'], 'title': row['title'], 'section': row['section'], 'quote': row['quote'],
                 'source_url': row['source_url'], 'as_at': row.get('as_at'), 'title_proven': title_proven}
        if outcome == 'none':
            buckets['new_person'].append(entry)
            continue
        if outcome == 'ambiguous':
            buckets['ambiguous'].append({**entry, 'candidates': ref})
            seen.update(ref)
            continue
        seen.add(ref)
        person = people_by_id[ref]
        entry = {**entry, 'person_id': ref, 'db_name': person.get('full_name')}
        roles = company_roles(person, org_id, org_names)
        db_titles = [r.get('role_title') for r in roles]
        if title_proven and any(titles_equivalent(row['title'], t) for t in db_titles):
            buckets['unchanged'].append(entry)
        elif roles and (not title_proven or title_key(row['title']) in GENERIC_TITLES):
            buckets['confirmed_present'].append({**entry, 'db_titles': db_titles})
        elif not title_proven:
            buckets['held_role_unverified'].append(entry)
        elif roles:
            buckets['title_change'].append({**entry, 'db_titles': db_titles})
        else:
            past = [r.get('role_title') for r in company_roles(person, org_id, org_names, current_only=False)]
            buckets['new_appointment'].append({**entry, 'db_past_roles_at_org': past})
    for person in people_by_id.values():
        if person['id'] in seen:
            continue
        for role in company_roles(person, org_id, org_names):
            item = {'person_id': person['id'], 'db_name': person.get('full_name'), 'db_title': role.get('role_title'),
                    'scope': _role_scope(role), 'linked': role.get('org_id') == org_id,
                    'action': 'investigate_only', 'reason': 'not confirmed by a current-month page; not evidence of departure'}
            covered = 'both' in captured_scopes or item['scope'] in captured_scopes
            buckets['not_on_page' if covered and item['scope'] != 'other' else 'outside_page_scope'].append(item)
    return buckets
