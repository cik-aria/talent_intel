"""Chain record-role-decisions (--live-check) and apply_role_decisions.py into one call.

Built for the browser-triggered flow in public/role-review.html via admin_server.py's job runner:
a reviewer submits an edited role-decision spec (the same schema_version:1 structure the CLI's
`role-decision-template` produces and a human would otherwise hand-edit), and this script records
it, live-checks it against the current PocketBase baseline, and - only if every row reached a
terminal decision (nothing left `pending`) - applies it and refreshes report caches.

Does not duplicate any verification logic: `record_role_decisions` and `apply_ready` remain the
sole places that validate/bind/apply a role decision. This script only sequences them and reports
outcomes distinctly, so a caller can never mistake "not ready" for "applied" or "applied" for
"failed" - matching the same misleading-outcome rules the two scripts it calls already enforce.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.role_decisions import record_role_decisions  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, type=Path,
                        help='role-decision input spec (schema_version 1: decision_path, '
                             'decision_sha256, reviewer, rows)')
    parser.add_argument('--dry-run', action='store_true',
                        help='record and live-check only; never applies even if ready')
    args = parser.parse_args(argv)

    report = {'stage': 'record', 'record': None, 'apply': None}
    try:
        record_result = record_role_decisions(args.input, live_check=True)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        report['error'] = str(exc)
        print(json.dumps(report, indent=2, default=str))
        return 6  # recording itself failed (bad input, stale hash, invalid row) - nothing applied

    report['record'] = record_result
    status = record_result.get('status')

    if args.dry_run or status != 'ready_for_apply':
        report['stage'] = 'recorded_not_applied'
        print(json.dumps(report, indent=2, default=str))
        # Distinct from apply_role_decisions.py's own exit codes (0-4): recording succeeded but
        # nothing was eligible to apply yet (pending/deferred rows, or --dry-run was requested).
        return 0 if args.dry_run else 5

    report['stage'] = 'apply'
    role_decision_path = record_result['role_decision_path']
    proc = subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'apply_role_decisions.py'),
         '--role-decision', role_decision_path],
        cwd=str(ROOT), capture_output=True, text=True)
    try:
        report['apply'] = json.loads(proc.stdout)
    except json.JSONDecodeError:
        report['apply'] = {'error': 'apply_role_decisions.py produced no parseable output',
                           'stdout': proc.stdout, 'stderr': proc.stderr}
    print(json.dumps(report, indent=2, default=str))
    return proc.returncode


if __name__ == '__main__':
    sys.exit(main())
