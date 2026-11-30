"""Apply ready role decisions and refresh reports after successful writes.

A report-refresh failure is reported separately from a database-write failure.
Retries reuse the original operation keys to recover committed outcomes."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.apply import apply_ready  # noqa: E402 (path must be set up first)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role-decision', required=True, type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)

    result = apply_ready(args.role_decision, dry_run=args.dry_run)
    report = {'database_update': 'not_applied', 'cache_refresh': 'not_attempted', 'apply_result': result}

    if args.dry_run:
        print(json.dumps(report, indent=2, default=str))
        return 0

    if result.get('any_applied'):
        # Includes `applied_with_discrepancy`: those rows COMMITTED, so the caches are stale and
        # must be rebuilt even though the row needs a human look afterwards.
        report['database_update'] = 'applied'
        build = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'refresh_reports.py'), '--publish'], cwd=ROOT)
        report['cache_refresh'] = 'succeeded' if build.returncode == 0 else 'failed'

    if result.get('any_discrepancy'):
        report['database_update'] = 'applied_with_discrepancy'
        print('WARNING: a write committed but the server applied a different number of roles than '
              'the approved operation implies. The canonical record HAS changed - inspect it and '
              'the audit row before applying anything else. Do NOT simply re-run.', file=sys.stderr)

    print(json.dumps(report, indent=2, default=str))
    # Exit codes are distinct so a scheduled caller never mistakes "nothing applied" or
    # "an unauthorised/rejected row" for success, and can tell a cache-refresh retry apart
    # from an apply that needs re-review.
    if report['cache_refresh'] == 'failed':
        return 3
    if result.get('any_discrepancy'):
        return 4  # committed, caches refreshed, but the write needs human inspection
    if result.get('any_rejected') or (result.get('any_conflict') and result.get('any_applied')):
        return 1
    if not result.get('any_applied'):
        return 2  # every actionable row conflicted or was skipped; nothing changed
    return 0


if __name__ == '__main__':
    sys.exit(main())
