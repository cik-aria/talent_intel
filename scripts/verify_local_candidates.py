"""Run local identity resolution + organisation/role-scope verification across every
candidates_extracted organisation from `scripts/process_captured.py`'s output.

No network, no LLM, no PocketBase writes - reads output/local_extraction_summary.json (and
the per-org result.json files it points at), a PocketBase snapshot (var/pb_cache/latest.json
by default), and re-checks evidence directly against var/ingestion/blobs/**.

Usage: python scripts/verify_local_candidates.py [--snapshot PATH] [--summary PATH]

Writes:
  output/local_verification_results.json  - full row-level verification records
  output/local_verification_report.md     - counts/breakdown for a human reader
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import atomic_json, utc_now  # noqa: E402
from talent_ingest.pocketbase import load_snapshot, people_by_id, resolve_snapshot_path  # noqa: E402
from talent_ingest import local_verification as lv  # noqa: E402


def organisations_by_org_id(snapshot):
    return {o['org_id']: o for o in snapshot['collections']['organisations'] if o.get('org_id')}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--snapshot', default=str(ROOT / 'var' / 'pb_cache' / 'latest.json'))
    parser.add_argument('--summary', default=str(ROOT / 'output' / 'local_extraction_summary.json'))
    args = parser.parse_args()

    summary = json.loads(Path(args.summary).read_text(encoding='utf-8'))
    candidate_entries = [r for r in summary['results'] if r['status'] == 'candidates_extracted']

    snapshot_path = resolve_snapshot_path(Path(args.snapshot))
    try:
        snapshot = load_snapshot(snapshot_path)
        snapshot_error = None
    except ValueError as exc:
        # A stale/unreadable snapshot must not silently downgrade to "no verification ran" -
        # report it as a hard freshness blocker instead of guessing eligibility.
        print('PocketBase snapshot could not be loaded fresh:', exc, file=sys.stderr)
        raise

    people = people_by_id(snapshot)
    name_index = lv.build_name_index(people)
    orgs = organisations_by_org_id(snapshot)

    rows_by_org = {}
    org_errors = {}
    for entry in candidate_entries:
        org_id = entry['org_id']
        try:
            result = json.loads(Path(entry['result']).read_text(encoding='utf-8'))
            if result.get('org_id') != org_id:
                raise ValueError('result organisation disagrees with batch entry')
            rows_by_org[org_id] = result.get('rows', [])
        except Exception as exc:  # noqa: BLE001 - one org's bad file must not block the batch
            org_errors[org_id] = f'{type(exc).__name__}: {exc}'
            rows_by_org[org_id] = []

    shared_shas = lv.find_shared_evidence_shas(rows_by_org)

    org_results = []
    for entry in candidate_entries:
        org_id = entry['org_id']
        if org_id in org_errors:
            org_results.append({'org_id': org_id, 'rows_checked': 0, 'row_results': [],
                                 'org_error': org_errors[org_id]})
            continue
        try:
            org_results.append(lv.verify_organisation(
                org_id, rows_by_org[org_id], orgs.get(org_id), people, name_index, shared_shas))
        except Exception as exc:  # noqa: BLE001 - isolate one org's failure from the rest
            org_results.append({'org_id': org_id, 'rows_checked': len(rows_by_org[org_id]),
                                 'row_results': [], 'org_error': f'{type(exc).__name__}: {exc}'})

    all_rows = [row for org in org_results for row in org['row_results']]
    outcome_counts = Counter(row['outcome'] for row in all_rows)
    org_not_in_pb = sum(1 for oid in rows_by_org if oid not in orgs)

    output = {
        'schema_version': 1, 'generated_at': utc_now(), 'authority_pb_snapshot': str(snapshot_path),
        'pb_snapshot_sha256': snapshot['sha256'], 'pb_snapshot_fetched_at': snapshot['fetched_at'],
        'organisations_checked': len(candidate_entries),
        'organisations_with_pipeline_errors': sum(bool(o.get('org_error')) for o in org_results),
        'organisations_not_found_in_pb_registry': org_not_in_pb,
        'shared_evidence_sha256_across_orgs': sorted(shared_shas),
        'rows_checked': len(all_rows),
        'outcome_counts': dict(outcome_counts),
        'unique_resolved_person_ids': sorted({row['candidate_person_id'] for row in all_rows
                                              if row.get('candidate_person_id')}),
        'organisations': org_results,
    }
    results_path = ROOT / 'output' / 'local_verification_results.json'
    atomic_json(results_path, output)

    report_lines = [
        '# Local identity resolution and org/role-scope verification results',
        '',
        f'Generated: {output["generated_at"]}',
        f'PocketBase snapshot: `{snapshot_path}` (fetched_at {snapshot["fetched_at"]}, '
        f'sha256 {snapshot["sha256"][:16]}...)',
        '',
        f'- Organisations checked: {output["organisations_checked"]}',
        f'- Organisations with a pipeline error (isolated, did not block others): '
        f'{output["organisations_with_pipeline_errors"]}',
        f'- Organisations referenced in local extraction output but not found in the current '
        f'PB organisation registry: {output["organisations_not_found_in_pb_registry"]}',
        f'- Rows checked: {output["rows_checked"]}',
        f'- Evidence blob sha256 values shared across more than one org_id (Etiqa-subsidiary-'
        f'style conflation risk): {len(output["shared_evidence_sha256_across_orgs"])}',
        f'- Unique PocketBase person IDs resolved: {len(output["unique_resolved_person_ids"])}',
        '',
        '## Outcome counts',
        '',
        '| Outcome | Rows |',
        '|---|---|',
    ]
    for outcome, count in sorted(outcome_counts.items(), key=lambda kv: -kv[1]):
        report_lines.append(f'| {outcome} | {count} |')
    (ROOT / 'output' / 'local_verification_report.md').write_text('\n'.join(report_lines) + '\n', encoding='utf-8')

    print(json.dumps({'organisations_checked': output['organisations_checked'],
                       'rows_checked': output['rows_checked'],
                       'outcome_counts': dict(outcome_counts)}, indent=2))


if __name__ == '__main__':
    main()
