"""Human-readable dry-run report. Contains personal names; keep it under ignored var/."""
from collections import Counter

LABELS = [
    ('unchanged', 'Unchanged (page matches the database)'),
    ('confirmed_present', 'Still listed; page shows no provable or only a generic title'),
    ('title_change', 'Title differs from the database: for review, not applied'),
    ('new_appointment', 'Existing person, new role at this company'),
    ('held_role_unverified', 'Held: known person, no current role here, title not provable'),
    ('new_person', 'Held: not in the database'),
    ('ambiguous', 'Held: name matches more than one person'),
    ('not_on_page', 'In the database, not confirmed by the current page (not a departure)'),
    ('outside_page_scope', 'In the database, outside the pages captured'),
]


def as_at(results):
    dates = sorted({c['fetched_at'][:10] for r in results for c in r['capture'] if c['usable']})
    return ', '.join(dates) or 'no usable page'


def summary_line(results):
    total = Counter()
    for r in results:
        for key, items in r['buckets'].items():
            total[key] += len(items)
        total['held_by_checks'] += sum(1 for row in r['rows'] if row['status'] == 'held')
        total['name_only_rows'] += sum(1 for row in r['rows'] if row['status'] == 'name_only')
    return ', '.join(f'{k}={v}' for k, v in sorted(total.items()))


def render(company_type, results):
    lines = [f'# General reader dry run: {company_type}', '',
             'No database writes. Accepted rows passed the exact-text checks; held rows did not.',
             f"Data as at: {as_at(results)} (current month). Only live pages fetched this month count as "
             'current; nothing in the database is current unless one of them confirms it.', '',
             '| Company | Pages OK | Rows | Held by checks | ' + ' | '.join(k for k, _ in LABELS) + ' |',
             '|---|---|---|---|' + '---|' * len(LABELS)]
    for r in results:
        ok = sum(1 for c in r['capture'] if c['usable'])
        held = sum(1 for row in r['rows'] if row['status'] == 'held')
        counts = ' | '.join(str(len(r['buckets'][k])) for k, _ in LABELS)
        lines.append(f"| {r['company']} | {ok}/{len(r['capture'])} | {len(r['rows'])} | {held} | {counts} |")
    for r in results:
        lines += ['', f"## {r['company']} ({r['org_id']})", '']
        for c in r['capture']:
            state = 'ok' if c['usable'] else f"FAILED: {c['reason']}"
            lines.append(f"- {c['scope']}: {c['url']} ({c['chars']} chars, {state})")
        held = [row for row in r['rows'] if row['status'] in ('held', 'report_only')]
        if held:
            lines += ['', '**Held or report-only rows**', '']
            lines += [f"- {row['name']} | {row['title']} | {row['reason']}" for row in held]
        for key, label in LABELS:
            items = r['buckets'][key]
            if not items or key in ('unchanged', 'confirmed_present'):
                continue
            lines += ['', f'**{label}**', '']
            for item in items:
                if 'db_title' in item:
                    lines.append(f"- {item['db_name']} | {item['db_title']} ({item['scope']})")
                elif key == 'title_change':
                    lines.append(f"- {item['name']} | page: {item['title']} | database: {'; '.join(item['db_titles'])}")
                else:
                    lines.append(f"- {item['name']} | {item['title']} | {item['section']}")
    return '\n'.join(lines) + '\n'
