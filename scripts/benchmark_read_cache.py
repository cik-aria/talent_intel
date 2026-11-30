"""Synthetic-scale memory check for private bounded cache staging.

This deliberately does not access production PocketBase or publish a reader pointer.
"""
import argparse
import json
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.read_cache_builder import stage_core_collections, verify_staged_core  # noqa: E402


class SyntheticPagedClient:
    def __init__(self, collections):
        self.collections = collections
        self.pages = 0

    def request(self, method, path):
        if method != 'GET':
            raise ValueError('benchmark is read-only')
        url = urlsplit(path)
        name = url.path.split('/')[3]
        args = parse_qs(url.query)
        size, page = int(args['perPage'][0]), int(args['page'][0])
        fields = set(args['fields'][0].split(','))
        rows = self.collections[name]
        self.pages += 1
        return {'items': [{key: value for key, value in row.items() if key in fields}
                          for row in rows[(page - 1) * size:page * size]],
                'totalItems': len(rows),
                'totalPages': max(1, (len(rows) + size - 1) // size)}


def make_rows(people, histories):
    companies = max(1, people // 8)
    return {
        'organisations': [{'id': f'c{i:08}', 'name': f'Syarikat Contoh {i}',
                           'org_id': f'ORG{i:05}', 'sector': 'Perkhidmatan'}
                          for i in range(companies)],
        'people': [{'id': f'p{i:08}', 'full_name': f'Nama Melayu {i} José 陈',
                    'location': 'Kuala Lumpur', 'legacy_payload': 'ARCHIVED' * 1024}
                   for i in range(people)],
        'person_history': [{'id': f'h{i:08}', 'person': f'p{i % people:08}',
                            'company': f'c{i % companies:08}',
                            'role_title': f'Pengarah Bahagian {i % 25}',
                            'company_name_raw': 'Nama asal syarikat',
                            'appointment_status': 'current' if i % 3 == 0 else 'ended',
                            'verification_status': 'verified' if i % 4 == 0 else 'unknown',
                            'notes': 'Synthetic long history ' * 20,
                            'legacy_payload': 'ARCHIVED' * 1024}
                           for i in range(histories)],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--people', type=int, default=3717)
    parser.add_argument('--histories', type=int, default=15374)
    parser.add_argument('--scale', type=int, default=1)
    args = parser.parse_args(argv)
    if min(args.people, args.histories, args.scale) < 1 or args.scale > 10:
        parser.error('positive people/histories and scale 1..10 required')
    rows = make_rows(args.people * args.scale, args.histories * args.scale)
    client = SyntheticPagedClient(rows)
    with tempfile.TemporaryDirectory(prefix='talent-v2-cache-bench-') as temp:
        tracemalloc.start()
        started = time.perf_counter()
        result = stage_core_collections(Path(temp), client, page_size=100)
        stage_duration = time.perf_counter() - started
        _current, stage_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        tracemalloc.start()
        started = time.perf_counter()
        verified = verify_staged_core(Path(temp), result['path'])
        verify_duration = time.perf_counter() - started
        _current, verify_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        if verified['counts'] != result['counts']:
            raise ValueError('staging and verification counts differ')
        output = {
            'fixture': 'synthetic, not a production PocketBase measurement',
            'people': len(rows['people']), 'histories': len(rows['person_history']),
            'companies': len(rows['organisations']), 'pages': client.pages,
            'shards': len(result['files']),
            'staged_bytes': sum(item['bytes'] for item in result['files'].values()),
            'staging_peak_tracemalloc_mib': round(stage_peak / 1048576, 2),
            'verification_peak_tracemalloc_mib': round(verify_peak / 1048576, 2),
            'staging_seconds': round(stage_duration, 2),
            'verification_seconds': round(verify_duration, 2),
            'verified_unpublished': verified['status'] == 'verified_unpublished',
            'elapsed_seconds': round(stage_duration + verify_duration, 2),
            'published': False,
        }
        print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
