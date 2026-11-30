"""Normalise a manually browsed roster CSV into a staged artifact for review.

Capture-only: writes nothing to PocketBase and proposes no changes. Raw values are
always preserved alongside normalised ones; anything that cannot be normalised
confidently is flagged for a human rather than guessed at.

Input columns: org_id,company,source_url,page_last_updated,retrieved_at,person_name,
role_title,category,appointment_date_stated,status_note
"""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MONTHS = {m.lower(): i for i, m in enumerate(
    ['January', 'February', 'March', 'April', 'May', 'June', 'July',
     'August', 'September', 'October', 'November', 'December'], start=1)}
FULL = re.compile(r'\b(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\b')
MONTH_YEAR = re.compile(r'\b([A-Za-z]+)\s+(\d{4})\b')
YEAR = re.compile(r'\b(\d{4})\b')
URL = re.compile(r'https?://\S+')
# Normal for a roster page; recorded on the row but not worth a reviewer's attention.
INFORMATIONAL = {'no_appointment_date'}


def split_source(value):
    """A bare URL plus whatever prose the collector appended to it.

    Cannot just take non-space characters: document URLs legitimately contain spaces
    (".../Key ASIC Berhad - Annual Report 2025.pdf"), so a filename extension wins over
    the first space, and an annotation is only assumed at " (".
    """
    value = (value or '').strip()
    if not value.lower().startswith(('http://', 'https://')):
        return '', value
    lower = value.lower()
    for extension in ('.pdf', '.aspx', '.html', '.htm'):
        index = lower.find(extension)
        if index != -1:
            end = index + len(extension)
            while end < len(value) and not value[end].isspace():
                end += 1
            return value[:end], value[end:].strip(' ()')
    cut = value.find(' (')
    if cut != -1:
        return value[:cut].strip(), value[cut:].strip(' ()')
    match = URL.match(value)
    url = match.group(0).rstrip('.,;') if match else ''
    return url, value[len(url):].strip(' ()')


def parse_date(value):
    """First date in the string, as an ISO partial. Never invents a day or month."""
    value = (value or '').strip()
    if not value:
        return '', ''
    match = FULL.search(value)
    if match and match.group(2).lower() in MONTHS:
        day, month, year = int(match.group(1)), MONTHS[match.group(2).lower()], int(match.group(3))
        if 1 <= day <= 31:
            return f'{year:04d}-{month:02d}-{day:02d}', 'day'
    match = MONTH_YEAR.search(value)
    if match and match.group(1).lower() in MONTHS:
        return f'{int(match.group(2)):04d}-{MONTHS[match.group(1).lower()]:02d}', 'month'
    match = YEAR.search(value)
    if match:
        return f'{int(match.group(1)):04d}', 'year'
    return '', ''


def count_dates(value):
    """Distinct dates mentioned. A month-year inside a full date is the same date, not another."""
    value = value or ''
    spans = [m.span() for m in FULL.finditer(value) if m.group(2).lower() in MONTHS]
    for match in MONTH_YEAR.finditer(value):
        if match.group(1).lower() not in MONTHS:
            continue
        if not any(start <= match.start() and match.end() <= end for start, end in spans):
            spans.append(match.span())
    return len(spans)


def normalise_name(value):
    return re.sub(r'\s+', ' ', (value or '').replace('’', "'").replace('‘', "'")).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv', required=True)
    parser.add_argument('--output', default=str(ROOT / 'var' / 'ingestion' / 'manual_rosters'))
    args = parser.parse_args()

    rows = list(csv.DictReader(open(args.csv, encoding='utf-8-sig')))
    people, notes = [], []
    by_org = defaultdict(list)
    for row in rows:
        by_org[row['org_id']].append(row)

    name_counts = {org: Counter(normalise_name(r['person_name']).casefold()
                                for r in rs if r['person_name'].strip())
                   for org, rs in by_org.items()}
    sparse = {org for org, rs in by_org.items()
              if sum(1 for r in rs if r['person_name'].strip()) == 1
              and any(r['status_note'].strip() for r in rs)}

    for row in rows:
        url, note = split_source(row['source_url'])
        raw_name = row['person_name'].strip()
        if not raw_name:
            notes.append({'org_id': row['org_id'], 'company': row['company'], 'source_url': url,
                          'role_title_raw': row['role_title'].strip(),
                          'status_note': row['status_note'].strip(),
                          'kind': 'vacancy' if row['role_title'].strip() else 'status'})
            continue

        name = normalise_name(raw_name)
        raw_date = row['appointment_date_stated'].strip()
        iso, precision = parse_date(raw_date)
        domain = re.sub(r'^https?://', '', url).split('/')[0] if url else ''

        flags = []
        if note:
            flags.append('source_url_had_annotation')
        if url.lower().endswith('.pdf') or '.pdf' in url.lower():
            flags.append('pdf_source')
        if raw_date and count_dates(raw_date) > 1:
            flags.append('multiple_events_in_date')
        if not raw_date:
            flags.append('no_appointment_date')
        if name_counts[row['org_id']][name.casefold()] > 1:
            flags.append('same_person_twice_in_company')
        if row['org_id'] in sparse:
            flags.append('sparse_capture_review_required')
        if row['category'].strip() not in ('board', 'management'):
            flags.append('category_unknown')

        people.append({
            'org_id': row['org_id'], 'company': row['company'].strip(),
            'person_name_raw': raw_name, 'person_name': name,
            'role_title_raw': row['role_title'].strip(), 'role_title': row['role_title'].strip(),
            'category': row['category'].strip() or 'unknown',
            'source_url': url, 'source_domain': domain, 'source_note': note,
            'page_last_updated': row['page_last_updated'].strip(),
            'retrieved_at': row['retrieved_at'].strip(),
            'appointment_date_raw': raw_date,
            'appointment_date': iso, 'appointment_date_precision': precision,
            'flags': flags,
        })

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    staged = {'kind': 'manual_roster_capture', 'version': 1, 'authority': 'manual_browse',
              'source_csv': str(Path(args.csv).resolve()),
              'people': people, 'notes': notes}
    (output / 'staged.json').write_text(json.dumps(staged, indent=2, ensure_ascii=False), encoding='utf-8')

    with (output / 'review.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['org_id', 'person_name', 'role_title', 'category', 'appointment_date',
                         'precision', 'appointment_date_raw', 'source_domain', 'flags'])
        for p in people:
            if set(p['flags']) - INFORMATIONAL:
                writer.writerow([p['org_id'], p['person_name'], p['role_title'], p['category'],
                                 p['appointment_date'], p['appointment_date_precision'],
                                 p['appointment_date_raw'], p['source_domain'], '|'.join(p['flags'])])

    flags = Counter(f for p in people for f in p['flags'])
    dated = sum(1 for p in people if p['appointment_date'])
    print(json.dumps({
        'people': len(people), 'companies_with_people': len({p['org_id'] for p in people}),
        'notes_rows': len(notes), 'with_appointment_date': dated,
        'flagged_for_review': sum(1 for p in people if set(p['flags']) - INFORMATIONAL),
        'flags': dict(flags.most_common()),
        'output': str(output),
    }, indent=2))


if __name__ == '__main__':
    main()
