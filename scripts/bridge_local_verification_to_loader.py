"""Bridge `scripts/verify_local_candidates.py`'s eligible rows into automated_etl.py's
existing loader contract, and produce a PLAN-ONLY (dry-run) report of what the loader would do.

No network. No PocketBase writes. No LLM calls. This never calls `automated_etl.execute()` or
`ReviewerClient` - it only builds the same operation-payload shape those already accept, so a
human/operator can review concrete, loader-compatible operations before any future apply step.

Usage: python scripts/bridge_local_verification_to_loader.py [--results PATH] [--snapshot PATH]

Reads `output/local_verification_results.json` (default) and the PocketBase snapshot it was
verified against (`var/pb_cache/latest.json` by default - must still match the recorded
`pb_snapshot_sha256`, or this raises rather than planning against a stale baseline).

Writes:
  output/local_verification_loader_plan.json  - full plan (operations/held/unchanged)
  output/local_verification_loader_plan.md    - counts summary for a human reader
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import atomic_json  # noqa: E402
from talent_ingest.pocketbase import load_snapshot, resolve_snapshot_path  # noqa: E402
from talent_ingest.local_verification_bridge import build_loader_plan, verify_only_summary  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--results', default=str(ROOT / 'output' / 'local_verification_results.json'))
    parser.add_argument('--snapshot', default=str(ROOT / 'var' / 'pb_cache' / 'latest.json'))
    args = parser.parse_args()

    results = json.loads(Path(args.results).read_text(encoding='utf-8'))
    snapshot_path = resolve_snapshot_path(Path(args.snapshot))
    try:
        snapshot = load_snapshot(snapshot_path)
    except ValueError as exc:
        print('PocketBase snapshot could not be loaded fresh:', exc, file=sys.stderr)
        raise

    # Pin to the verification pass's own recorded timestamp rather than wall-clock time, so
    # re-running this script against the same inputs produces a byte-identical plan (same
    # determinism guarantee as automated_etl.plan_rows pinning to review['observed_at']).
    plan = build_loader_plan(results, snapshot, observed_at=results.get('generated_at'))
    summary = verify_only_summary(plan)

    plan_path = ROOT / 'output' / 'local_verification_loader_plan.json'
    atomic_json(plan_path, plan)

    held_reasons = Counter(h.get('detail', h.get('reason')) for h in plan['held']
                            if h.get('reason') == 'held_loader_unsupported_shape')
    other_held = Counter(h['reason'] for h in plan['held'] if h.get('reason') != 'held_loader_unsupported_shape')

    lines = [
        '# Local-verification bridge diagnostic (non-executable, no writes)',
        '',
        f'Source verification results: `{args.results}`',
        f'PocketBase snapshot: `{snapshot_path}` (sha256 {snapshot["sha256"][:16]}...)',
        '',
        f'- Eligible rows considered: '
        f'{sum(1 for o in results["organisations"] for r in o["row_results"] if r["outcome"] == "eligible_existing_person_role_operation")}',
        f'- Loader-compatible operations produced (plan-only, not applied): {len(plan["operations"])}',
        f'- Unchanged (confirm_existing - title already matches live record, nothing to write): {len(plan["unchanged"])}',
        f'- Held (source/identity/role verification or payload translation): {len(plan["held"])}',
        '',
        '## held_loader_unsupported_shape breakdown (by detail)',
        '',
        '| Detail | Rows |',
        '|---|---|',
    ]
    for detail, count in sorted(held_reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f'| {detail} | {count} |')
    lines += ['', '## Other held reasons', '', '| Reason | Rows |', '|---|---|']
    for reason, count in sorted(other_held.items(), key=lambda kv: -kv[1]):
        lines.append(f'| {reason} | {count} |')
    lines.append('')
    (ROOT / 'output' / 'local_verification_loader_plan.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    print(json.dumps(summary, indent=2))
    print(json.dumps({'operations': len(plan['operations']), 'unchanged': len(plan['unchanged']),
                       'held': len(plan['held'])}, indent=2))


if __name__ == '__main__':
    main()
