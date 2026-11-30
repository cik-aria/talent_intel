"""Offline FGV candidates only; no canonical writes or source acquisition."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts.rehearse_leadership_extraction import _bind
from talent_ingest.pocketbase import load_snapshot
from talent_ingest.fgv_roster import extract_fgv


def _quote(content, evidence):
    start, end = evidence.get('start_char'), evidence.get('end_char')
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content)
            or content[start:end] != evidence.get('quote')):
        raise ValueError('candidate quote mismatch')


def process_fgv(row, organisation, review_dir):
    if row.get('org_id') != 'ORG00514':
        raise ValueError('FGV only')
    if row.get('verification_status') != 'verified_endpoint' or row.get('semantic_verified') is not True:
        raise ValueError('verified endpoint required')
    _, page, manifest = _bind(row, organisation, review_dir)
    result = extract_fgv(manifest, row['org_id'])
    if any(result.get(key) != expected for key, expected in (('coverage', 'unverified'),
            ('identity_resolution', 'pending'), ('database_update', 'not_applied'))):
        raise ValueError('candidate-only adapter contract violated')
    for candidate in result.get('rows', []):
        evidence = candidate['evidence']
        _quote(page['content'], evidence)
        if candidate.get('identity_status') != 'unresolved':
            raise ValueError('candidate identity must remain unresolved')
        for key, expected in (('source_url', page['url']), ('sha256', page['sha256']),
                              ('observed_at', page['fetched_at'])):
            if evidence.get(key) != expected:
                raise ValueError('candidate source binding mismatch: ' + key)
        if Path(evidence['source_manifest']).resolve() != Path(manifest).resolve():
            raise ValueError('candidate manifest mismatch')
        fields = evidence.get('fields', {})
        if set(fields) != {'name', 'position', 'profile_target'}:
            raise ValueError('candidate field evidence missing')
        for value in fields.values():
            _quote(page['content'], value)
            if not evidence['start_char'] <= value['start_char'] < value['end_char'] <= evidence['end_char']:
                raise ValueError('field quote outside card')
    return {'company_id': row['company_id'], 'url': row['url'], 'result': result}



def diagnose_fgv(row, organisation, review_dir):
    try:
        return process_fgv(row, organisation, review_dir)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {'company_id': row.get('company_id'), 'url': row.get('url'), 'result': {
            'status': 'held', 'reason': str(exc), 'rows': [], 'coverage': 'unverified',
            'identity_resolution': 'pending', 'database_update': 'not_applied'}}


def rehearse(review_path, pb_path, output):
    review_path = Path(review_path)
    review = json.loads(review_path.read_text(encoding='utf-8'))
    pb = load_snapshot(pb_path)
    if review.get('snapshot_sha256') != pb['sha256']:
        raise ValueError('review PocketBase snapshot binding mismatch')
    orgs = {r['id']: r for r in pb['collections']['organisations']}
    rows = [r for r in review['rows'] if r.get('org_id') == 'ORG00514']
    if len(rows) != 2 or len({r['url'] for r in rows}) != 2:
        raise ValueError('expected two distinct FGV source endpoints')
    results = [diagnose_fgv(r, orgs.get(r['company_id'], {}), review_path.parent) for r in rows]
    report = {'kind': 'offline_fgv_candidates', 'pb_snapshot_sha256': pb['sha256'],
              'candidate_count': sum(len(r['result']['rows']) for r in results),
              'held_endpoints': sum(r['result'].get('status') == 'held' for r in results),
              'coverage': 'unverified', 'identity_resolution': 'pending',
              'database_writes': 0, 'network_calls': 0, 'paid_calls': 0, 'results': results}
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review', default='var/leadership_url_review/verified_review.json')
    parser.add_argument('--pb', default='var/pb_cache/latest.json')
    parser.add_argument('--output', default='var/leadership_extraction/fgv_candidates.json')
    args = parser.parse_args()
    report = rehearse(args.review, args.pb, args.output)
    print(json.dumps({k: report[k] for k in ('candidate_count', 'held_endpoints', 'coverage', 'identity_resolution', 'database_writes')}))


if __name__ == '__main__':
    main()
