"""Dry run of the general reader for one company type. Reads PocketBase only through a
verified local snapshot and never writes to it.

    python -m talent_ingest.general_reader run --type GLIC --out var/general_reader/glic \
        --main D:/git/solutions/talent_pipeline
"""
import argparse
import csv
import json
import re
import subprocess
from pathlib import Path

from ..artifacts import atomic_json, load_snapshot
from ..pocketbase import load_snapshot as load_pb_snapshot
from .. import data_sources
from . import access, checks, diff, extract, report
from .capture import capture_company

ROOT = Path(__file__).resolve().parents[2]


def _companies(main, company_type=None, org_ids=()):
    """Companies of one type, or the named organisations. An unknown organisation id is an error."""
    rows = list(csv.DictReader(open(Path(main) / 'config' / 'companies.csv', encoding='utf-8')))
    wanted = list(dict.fromkeys(org_ids))
    missing = [o for o in wanted if not any(r['org_id'] == o for r in rows)]
    if missing:
        raise SystemExit(f"organisation not in config/companies.csv: {', '.join(missing)}")
    seen, out = set(), []
    for row in rows:
        if row['org_id'] in seen:
            continue
        if wanted:
            if row['org_id'] not in wanted:
                continue
        elif row['type'] != company_type:
            continue
        seen.add(row['org_id'])
        out.append(row)
    return out


def _exclusions(org_id, config):
    entry = config.get(org_id)
    return entry.get('exclude_sections', []) if isinstance(entry, dict) else []


def _pages(org, config, listed=False):
    """Pages to read. With the data_sources list (listed=True) only its active rows count, so a page
    an admin removed is never read again from the organisation's own leadership_url."""
    if listed:
        return (config.get(org['org_id']) or {}).get('pages', [])
    entry = config.get(org['org_id'])
    if isinstance(entry, dict):
        return entry['pages']
    if entry:
        return entry
    urls = [u.strip() for u in re.split(r'[|\r\n]+', org.get('leadership_url') or '') if u.strip()]
    return [{'url': u, 'scope': 'both'} for u in urls]


def _database(main):
    """Snapshot, organisations, people and name index. Merged duplicates are hidden records and are
    never matched against: their roles now live on the kept person."""
    snapshot = load_pb_snapshot(Path(main) / 'var' / 'pb_cache' / 'latest.json')
    orgs = {o['org_id']: o for o in snapshot['collections']['organisations']}
    people = [p for p in snapshot['collections']['people'] if not p.get('merged_into')]
    return snapshot, orgs, {p['id']: p for p in people}, diff.build_index(people)


def _read_pages(pages, org, out, key, client, model, exclude=()):
    """Extract (cached per page and model rules) and check every page; returns the checked rows."""
    checked = []
    for number, page in enumerate(pages, 1):
        ext_path = out / 'extractions' / f'{key}__{number}.json'
        extraction = json.loads(ext_path.read_text(encoding='utf-8')) if ext_path.exists() else {}
        if not extract.reusable(extraction, page['sha256']):
            extraction = {'url': page['url'], 'sha256': page['sha256'], 'model': model,
                          'prompt_sha256': extract.prompt_sha256(model),
                          **extract.extract_page(client, model, org['name'], page)}
            atomic_json(ext_path, extraction)
        cutoff = int(page['fetched_at'][:4])
        stale_page = checks.page_dated_before(page['content'], cutoff)
        for person in extraction.get('people', []):
            result = checks.check_row(person, page['content'], cutoff)
            if stale_page and result['status'] != 'held':
                result.update(status='held', reason=f'page dated {max(stale_page)}, before {cutoff}')
            if any(s in (result['section'] or '').lower() for s in exclude):
                result.update(status='held', reason='section belongs to another organisation')
            checked.append({**result, 'source_url': page['url'], 'source_sha256': page['sha256'],
                            'as_at': page['fetched_at'][:10]})
    checks.mark_conflicts(checked)
    return checked


def run_annual(args):
    """Latest annual report for the companies whose web pages are missing board or management."""
    from dotenv import dotenv_values
    import anthropic
    from ..artifacts import save_snapshot, utc_now
    from . import annual_report
    env = dotenv_values(Path(args.main) / '.env')
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    snapshot, orgs, people_by_id, index = _database(args.main)
    ar = Path(args.reports)
    sections = json.loads((ar / 'sol_sections.json').read_text(encoding='utf-8'))
    links = {x['org_id']: x for x in json.loads((ar / 'sol_links.json').read_text(encoding='utf-8'))}
    needs = {x['org_id']: x['need'] for x in json.loads((ar / 'targets.json').read_text(encoding='utf-8'))}
    client = anthropic.Anthropic(api_key=env['ANTHROPIC_API_KEY'])
    model = extract.latest_model(client)
    atomic_json(out / 'inputs.json', {'source': 'annual_report', 'pb_snapshot_sha256': snapshot['sha256'],
                                      'pb_snapshot_fetched_at': snapshot['fetched_at'], 'model': model,
                                      'prompt_sha256': extract.prompt_sha256(model)})
    gate = access.Gate()
    results = []
    for entry in sections:
        org_id = entry['org_id']
        org = orgs.get(org_id)
        if org is None:
            continue
        state_path = out / 'companies' / f'{org_id}.json'
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding='utf-8'))
        else:
            pages, meta = annual_report.capture_report(entry, links.get(org_id, {}), needs.get(org_id, 'board_and_management'),
                                                       gate, args.cache)
            manifest = None
            if pages:
                fetched_at = utc_now()
                manifest = str(save_snapshot(out / 'ingestion', company=org['name'], org_id=org_id,
                                             website=org.get('website') or meta['url'],
                                             pages=[{'url': p['url'], 'fetched_at': fetched_at, 'content': p['content'],
                                                     'format': 'markdown'} for p in pages], failures=[]))
            state = {'org_id': org_id, 'company': org['name'], 'manifest': manifest, 'report': meta,
                     'scopes': sorted({p['scope'] for p in pages})}
            atomic_json(state_path, state)
        bundle = load_snapshot(state['manifest'], allow_partial=True, max_age_hours=48) if state['manifest'] else {'pages': []}
        checked = _read_pages(bundle['pages'], org, out, org_id, client, model)
        org_names = {org.get('name'), org.get('full_name'), entry.get('company')}
        buckets = diff.diff_company(org_id, org_names, checked, people_by_id, index, set(state['scopes']))
        capture = [{'url': s_url, 'scope': ','.join(state['scopes']) or '-', 'usable': bool(state['manifest']),
                    'reason': state['report']['reason'], 'chars': sum(s.get('chars', 0) for s in state['report']['sections']),
                    'fetched_at': bundle['pages'][0]['fetched_at'] if bundle['pages'] else ''}
                   for s_url in [state['report']['url']]]
        results.append({'org_id': org_id, 'company': org['name'], 'capture': capture, 'report': state['report'],
                        'rows': checked, 'buckets': buckets})
        atomic_json(out / 'checks' / f'{org_id}.json', results[-1])
        print(org_id, org['name'][:40], state['report']['reason'] or 'ok', len(checked), 'rows', flush=True)
    atomic_json(out / 'report.json', results)
    (out / 'report.md').write_text(report.render('Annual reports', results), encoding='utf-8')
    print(report.summary_line(results))


def run(args):
    from dotenv import dotenv_values
    import anthropic
    env = dotenv_values(Path(args.main) / '.env')
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    snapshot, orgs, people_by_id, index = _database(args.main)
    config, page_source = data_sources.reader_config(ROOT)
    print('pages from', page_source, flush=True)
    git_sha = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    client = anthropic.Anthropic(api_key=env['ANTHROPIC_API_KEY'])
    model = extract.latest_model(client)
    atomic_json(out / 'inputs.json', {'company_type': args.type, 'org_ids': list(args.org or []), 'pb_snapshot_sha256': snapshot['sha256'],
                                      'pb_snapshot_fetched_at': snapshot['fetched_at'], 'model': model,
                                      'prompt_sha256': extract.prompt_sha256(model), 'page_source': page_source, 'code_git_sha': git_sha,
                                      'code_dirty': True})
    gate = access.Gate()
    results = []
    for row in _companies(args.main, args.type, args.org):
        org = orgs[row['org_id']]
        company = {'org_id': row['org_id'], 'company': org['name'], 'website': org.get('website')}
        pages = _pages(org, config, page_source == 'data_sources')
        state_path = out / 'companies' / f"{row['org_id']}.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding='utf-8'))
        else:
            manifest, meta = capture_company(company, pages, env['FIRECRAWL_API_KEY'], out / 'ingestion', gate)
            state = {'org_id': row['org_id'], 'company': org['name'], 'manifest': manifest, 'capture': meta}
            atomic_json(state_path, state)
        usable = any(m['usable'] for m in state['capture'])
        bundle = load_snapshot(state['manifest'], allow_partial=True, max_age_hours=48) if usable else {'pages': []}
        scopes = {m['scope'] for m in state['capture'] if m['usable']}
        exclude = [s.lower() for s in _exclusions(row['org_id'], config)]
        # Cut-off: the current year of capture. A live page fetched this month is the evidence
        # date; a page or section that prints an earlier as-at date is not current.
        checked = _read_pages(bundle['pages'], org, out, row['org_id'], client, model, exclude)
        org_names = {org.get('name'), org.get('full_name'), row['company']}
        buckets = diff.diff_company(row['org_id'], org_names, checked, people_by_id, index, scopes)
        results.append({'org_id': row['org_id'], 'company': org['name'], 'capture': state['capture'],
                        'rows': checked, 'buckets': buckets})
        atomic_json(out / 'checks' / f"{row['org_id']}.json", results[-1])
    atomic_json(out / 'report.json', results)
    (out / 'report.md').write_text(report.render(args.type or 'Selected organisations', results), encoding='utf-8')
    print(report.summary_line(results))


def gate_all(args):
    """Run only the access gate over every registered page of every active company."""
    rows = list(csv.DictReader(open(Path(args.main) / 'config' / 'companies.csv', encoding='utf-8')))
    config, page_source = data_sources.reader_config(ROOT)
    print('pages from', page_source, flush=True)
    gate, seen, results = access.Gate(), set(), []
    for row in rows:
        if row['org_id'] in seen or row['type'].startswith(('Delisted', 'Defunct')):
            continue
        seen.add(row['org_id'])
        org = {'org_id': row['org_id'], 'leadership_url': ''}
        for page in _pages(org, config, page_source == 'data_sources'):
            results.append({'org_id': row['org_id'], 'company': row['company'], 'type': row['type'],
                            'url': page['url'], 'scope': page['scope'], **gate.check(page['url'])})
            print(results[-1]['org_id'], results[-1]['reason'], page['url'], flush=True)
    atomic_json(Path(args.out), results)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m talent_ingest.general_reader')
    sub = parser.add_subparsers(dest='command', required=True)
    r = sub.add_parser('run', help='capture, extract, check and diff one company type (no DB writes)')
    r.add_argument('--type', help='company type from config/companies.csv')
    r.add_argument('--org', action='append', help='organisation id; repeat for several. Replaces --type')
    r.add_argument('--out', required=True)
    r.add_argument('--main', required=True, help='checkout holding .env, config/companies.csv and var/pb_cache')
    g = sub.add_parser('gate', help='run the access gate over every registered page; no capture')
    g.add_argument('--out', required=True)
    g.add_argument('--main', required=True)
    a = sub.add_parser('annual', help='read the latest annual report where web pages miss board or management (no DB writes)')
    a.add_argument('--reports', required=True, help='folder holding sol_links.json, sol_sections.json and targets.json')
    a.add_argument('--cache', required=True, help='where downloaded PDFs are kept (outside the repository)')
    a.add_argument('--out', required=True)
    a.add_argument('--main', required=True)
    args = parser.parse_args(argv)
    if args.command == 'run' and bool(args.type) == bool(args.org):
        parser.error('give either --type or --org')
    {'gate': gate_all, 'annual': run_annual}.get(args.command, run)(args)


if __name__ == '__main__':
    main()
