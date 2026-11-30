"""Explicit private full-corpus rehearsal; never loaded by unittest discovery.

Run from repo root: python tests/rehearse_relational_corpus.py --snapshot var/pb_cache/latest.json
Mirrors saved records into a NEW loopback DB with inferred snapshot-shaped fields.
This is not an exact production-schema backup restore or a production deploy tool.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from relational_fixture import Fixture
from talent_ingest.migration import load_historical_snapshot, save_bundle, backfill, verify_backfill
from talent_ingest.relational_schema import migrate
from talent_ingest.pocketbase import checksum

SYSTEM = {'id', 'created', 'updated', 'collectionId', 'collectionName', 'expand'}


def inferred_fields(records):
    fields = []
    for name in sorted(set().union(*(r.keys() for r in records)) - SYSTEM):
        types = {type(r[name]) for r in records if r.get(name) is not None}
        kind = ('bool' if types <= {bool} else 'number' if types <= {int, float} else
                'text' if types <= {str} else 'json')
        if name == 'roles': kind = 'json'
        field = {'name': name, 'type': kind}
        if kind == 'json': field['options'] = {'maxSize': 10000000}
        fields.append(field)
    return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True)
    args = parser.parse_args()
    snapshot = load_historical_snapshot(args.snapshot)
    pb = Fixture(ROOT / 'scripts/pb_rehearsal_hooks/relational_shadow.pb.js')
    try:
        client = pb.client
        client.request('POST', '/api/collections', {'name': 'talent_migration_sandbox', 'type': 'base',
                      'schema': [{'name': 'purpose', 'type': 'text'}]})
        client.request('POST', '/api/collections/talent_migration_sandbox/records', {'purpose': 'relational-shadow-only'})
        for name in ('organisations', 'people'):
            records = snapshot['collections'][name]
            client.request('POST', '/api/collections', {'name': name, 'type': 'base', 'schema': inferred_fields(records)})
            for index, record in enumerate(records):
                payload = {k:v for k,v in record.items() if k not in SYSTEM or k == 'id'}
                client.request('POST', '/api/collections/' + name + '/records', payload)
                if (index + 1) % 500 == 0: print(f'Seeded {index + 1} {name}', flush=True)
        before = {n: checksum(client.records(n)) for n in ('people', 'organisations')}
        manifest = save_bundle(snapshot, pb.root / 'bundle')
        print(json.dumps(migrate(client, dry_run=False)), flush=True)
        # Additive fields legitimately appear; baseline is post-schema, pre-backfill.
        before = {n: checksum(client.records(n)) for n in ('people', 'organisations')}
        def progress(_person, counts):
            total = sum(counts.values())
            if total % 500 == 0: print(f'Checkpointed {total} people', flush=True)
        first = backfill(client, manifest, snapshot, after_person=progress)
        verified = verify_backfill(client, manifest, snapshot)
        second = backfill(client, manifest, snapshot, after_person=progress)
        assert {n: checksum(client.records(n)) for n in before} == before, 'Canonical masters changed'
        assert len(client.records('person_history')) == manifest['summary']['histories']
        assert len(client.records('record_evidence')) == manifest['summary']['histories']
        pb.restore_copy()
        restored_snapshot = load_historical_snapshot(pb.restored_bundle / 'snapshot.json')
        restored_manifest = json.loads((pb.restored_bundle / 'manifest.json').read_text(encoding='utf-8'))
        restored = verify_backfill(pb.client, restored_manifest, restored_snapshot)
        assert {n: checksum(pb.client.records(n)) for n in before} == before, 'Restore changed canonical masters'
        report = {'pocketbase_version': '0.22.14', 'fixture': str(pb.root),
                  'schema_note': 'inferred snapshot shape, not exact production schema',
                  'snapshot_sha256': snapshot['sha256'], 'manifest_sha256': manifest['sha256'],
                  'summary': manifest['summary'], 'first_run': first, 'second_run': second,
                  'verification': verified, 'restored_verification': restored,
                  'canonical_masters_unchanged': True}
        path = ROOT / 'var/relational_migration/full-corpus-result.json'
        path.write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report), flush=True)
    finally:
        pb.close()


if __name__ == '__main__': main()
