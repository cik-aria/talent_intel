"""Set up and feed the data_sources list. Every command that changes the database needs --apply.

  plan                      what would be created and seeded; reads local files only
  create-collection         create the data_sources collection (only that collection)
  seed                      add the listed pages and feeds that are not in the collection yet
  record-run RUN_DIR        write pull receipts from a finished general_reader run folder

Run from the app root. The database address and login come from .env (POCKETBASE_URL,
PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD) exactly as talent_ingest.pocketbase reads them.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest import data_sources as ds  # noqa: E402

BURSA_SUMMARY = ROOT / 'var' / 'bursa_year_20261101' / 'final-summary.json'


def organisations():
    from talent_ingest.pocketbase import load_snapshot
    return load_snapshot(ROOT / 'var' / 'pb_cache' / 'latest.json', max_age_hours=24 * 30)['collections']['organisations']


def seed_plan():
    pages = json.loads((ROOT / 'config' / 'leadership_pages.json').read_text(encoding='utf-8'))
    rows = ds.apply_receipts(ds.seed_rows(pages, organisations()), ds.receipts_from_runs(ROOT))
    if BURSA_SUMMARY.is_file():
        as_of = json.loads(BURSA_SUMMARY.read_text(encoding='utf-8')).get('as_of')
        for row in rows:
            if row['kind'] == 'bursa' and as_of and not row.get('last_pull_at'):
                row.update(last_pull_at=ds.iso(as_of + 'T00:00:00Z'), last_attempt_at=ds.iso(as_of + 'T00:00:00Z'),
                           last_pull_status='ok (date from the 1 Nov 2026 Bursa review summary)')
    return rows


def client_request():
    import requests
    from talent_ingest.pocketbase import Client
    client = Client.from_env()

    def request(method, path, body=None):
        response = requests.request(method, client.url + path, json=body, headers={'Authorization': 'Bearer ' + client.token},
                                    timeout=60, allow_redirects=False)
        if not response.ok:
            raise RuntimeError('HTTP %d %s' % (response.status_code, response.text[:200]))
        return response.json()
    return client, request


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('plan')
    for name in ('create-collection', 'seed'):
        sub.add_parser(name).add_argument('--apply', action='store_true')
    rec = sub.add_parser('record-run')
    rec.add_argument('run_dir')
    rec.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)

    if args.command == 'plan' or (args.command == 'seed' and not args.apply):
        rows = seed_plan()
        kinds = {}
        for row in rows:
            kinds[row['kind']] = kinds.get(row['kind'], 0) + 1
        print('rows to list:', len(rows), kinds)
        print('with a pull date:', sum(1 for r in rows if r.get('last_pull_at')),
              '| attempted but blocked:', sum(1 for r in rows if (r.get('last_pull_status') or '').startswith('blocked')),
              '| no receipt:', sum(1 for r in rows if not r.get('last_attempt_at')))
        print('dry run; nothing written' if args.command == 'seed' else '')
        return
    if args.command == 'create-collection':
        if not args.apply:
            print('would create collection', ds.COLLECTION, 'with null API rules; nothing written. Use --apply.')
            return
        _, request = client_request()
        print('created' if ds.create_collection(request) else 'already exists')
    elif args.command == 'seed':
        _, request = client_request()
        print('added', ds.seed_collection(request, seed_plan()))
    elif args.command == 'record-run':
        receipts = ds.receipts_from_runs_in(Path(args.run_dir))
        print(len(receipts), 'pages in the run')
        if not args.apply:
            print('dry run; nothing written. Use --apply.')
            return
        client, _ = client_request()
        done = skipped = 0
        for key, found in receipts.items():
            listed = False
            if found['success']:
                listed = ds.record_pull(client, 'https://' + key, ok=True, at=found['success'])
            if found['attempt'] > found['success']:   # the latest attempt failed: record it after the success
                listed = ds.record_pull(client, 'https://' + key, ok=False, at=found['attempt'],
                                        status=found['status'].replace('blocked: ', '')) or listed
            done, skipped = done + listed, skipped + (not listed)
        print('recorded', done, '| not in the list', skipped)


if __name__ == '__main__':
    main()
