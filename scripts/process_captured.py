"""Process saved captures locally. No paid API calls, scraping or database writes."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import atomic_json
from talent_ingest.local_rosters import extract_local

def process(root, ids):
    """Extract every id in `ids` that has a successfully fetched capture under
    <root>/var/ingestion/runs, writing one result.json per organisation and returning the run
    summary dict (including the per-organisation 'results' list). Pure of argv/stdout so it can be
    exercised directly in tests against a throwaway root."""
    latest = {}
    for path in (root / 'var/ingestion/runs').glob('*/manifest.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        oid = data.get('org_id')
        # Only ever consider the latest *successfully fetched* manifest for an org. A later
        # failed/partial re-capture attempt must never shadow an earlier good fetch - the good
        # source content still exists and is still the right basis for extraction.
        if oid in ids and data.get('status') == 'fetched' and (
                oid not in latest or data['created_at'] > latest[oid][0]['created_at']):
            latest[oid] = (data, path)
    results = []
    out = root / 'var/ingestion/local_rosters'
    for oid, (data, path) in sorted(latest.items()):
        try:
            result = extract_local(path, oid)
        except Exception as exc:
            # A bad/unsupported record for one organisation must never block correct extraction
            # for others: catch broadly here (not just ValueError/OSError/KeyError) so an
            # unanticipated adapter bug (TypeError, AttributeError, IndexError, ...) still holds
            # just that one org instead of crashing the whole batch run.
            result = {'org_id': oid, 'status': 'held',
                      'reason': f'{type(exc).__name__}: {exc}', 'rows': [],
                      'source_manifest': str(path), 'provider_calls': 0, 'database_update': 'not_applied'}
        target = out / data['run_id'] / 'result.json'
        atomic_json(target, result)
        results.append({'org_id': oid, 'status': result['status'], 'rows': len(result['rows']),
                        'reason': result.get('reason'), 'result': str(target)})
    return {'counts': dict(Counter(r['status'] for r in results)), 'organisations': len(results),
            'provider_calls': 0, 'database_writes': 0, 'results': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', type=Path, default=ROOT / 'companies.txt')
    args = parser.parse_args()
    ids = {line.strip() for line in args.batch.read_text(encoding='utf-8-sig').splitlines() if line.strip()}
    summary = process(ROOT, ids)
    atomic_json(ROOT / 'output/local_extraction_summary.json', summary)
    print(json.dumps({k: v for k, v in summary.items() if k != 'results'}))
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
