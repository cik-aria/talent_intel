"""Offline ingestion inspection. No providers are imported for replay."""
import argparse
import json
from pathlib import Path
import sys
from .artifacts import chunk_text, load_snapshot
from .planner import plan_roster

ROOT = Path(__file__).resolve().parents[1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    replay = commands.add_parser('replay', help='Verify saved evidence and report complete chunks')
    replay.add_argument('--manifest', required=True, type=Path)
    replay.add_argument('--offline', required=True, action='store_true')
    plan = commands.add_parser('plan', help='Preview a canonical organisation without API calls')
    plan.add_argument('--org', required=True)
    plan.add_argument('--snapshot', type=Path)
    plan.add_argument('--mode', choices=['roster'], default='roster')
    plan.add_argument('--dry-run', required=True, action='store_true')
    extract_parser = commands.add_parser('extract', help='Extract a structured snapshot without providers')
    extract_parser.add_argument('--org', required=True)
    extract_parser.add_argument('--manifest', required=True, type=Path)
    extract_parser.add_argument('--offline', required=True, action='store_true')
    extract_parser.add_argument('--dry-run', action='store_true')
    review_parser = commands.add_parser('review', help='Propose identity and role changes without applying them')
    review_parser.add_argument('--extraction', required=True, type=Path)
    review_parser.add_argument('--snapshot', required=True, type=Path)
    review_parser.add_argument('--offline', required=True, action='store_true')
    review_parser.add_argument('--dry-run', action='store_true')
    template_parser = commands.add_parser('decision-template', help='Write a pending reviewer input template')
    template_parser.add_argument('--review', required=True, type=Path)
    template_parser.add_argument('--output', required=True, type=Path)
    decision_parser = commands.add_parser('record-decisions', help='Validate and record explicit reviewer decisions')
    decision_parser.add_argument('--input', required=True, type=Path)
    decision_mode=decision_parser.add_mutually_exclusive_group(required=True)
    decision_mode.add_argument('--offline', action='store_true')
    decision_mode.add_argument('--live-check', action='store_true')
    decision_parser.add_argument('--dry-run', action='store_true')
    commands.add_parser('refresh-db-cache', help='Refresh disposable JSON snapshot from live PocketBase')
    role_template_parser = commands.add_parser('role-decision-template', help='Write a pending role-decision input template')
    role_template_parser.add_argument('--decision', required=True, type=Path)
    role_template_parser.add_argument('--output', required=True, type=Path)
    role_decision_parser = commands.add_parser('record-role-decisions', help='Validate and record explicit role decisions')
    role_decision_parser.add_argument('--input', required=True, type=Path)
    role_decision_mode = role_decision_parser.add_mutually_exclusive_group(required=True)
    role_decision_mode.add_argument('--offline', action='store_true')
    role_decision_mode.add_argument('--live-check', action='store_true')
    role_decision_parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'refresh-db-cache':
            from .pocketbase import refresh
            print(json.dumps({'authority':'pocketbase','snapshot_path':str(refresh())}))
            return 0
        if args.command == 'role-decision-template':
            from .role_decisions import make_role_template
            from .artifacts import atomic_json
            if args.output.exists():
                raise ValueError('template output already exists; choose a new path')
            atomic_json(args.output, make_role_template(args.decision))
            print(json.dumps({'status': 'pending', 'template_path': str(args.output.resolve())}))
            return 0
        if args.command == 'record-role-decisions':
            from .role_decisions import record_role_decisions
            print(json.dumps(record_role_decisions(args.input, dry_run=args.dry_run, live_check=args.live_check), ensure_ascii=True, indent=2))
            return 0
        if args.command == 'decision-template':
            from .decisions import make_template
            from .artifacts import atomic_json
            if args.output.exists():
                raise ValueError('template output already exists; choose a new path')
            atomic_json(args.output, make_template(args.review))
            print(json.dumps({'status': 'pending', 'template_path': str(args.output.resolve())}))
            return 0
        if args.command == 'record-decisions':
            from .decisions import record
            print(json.dumps(record(args.input, dry_run=args.dry_run, live_check=args.live_check), ensure_ascii=True, indent=2))
            return 0
        if args.command == 'review':
            from .identity import review
            print(json.dumps(review(args.extraction, args.snapshot, dry_run=args.dry_run), ensure_ascii=True, indent=2))
            return 0
        if args.command == 'extract':
            from .deterministic import extract
            result = extract(args.manifest, args.org, dry_run=args.dry_run)
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return 0
        if args.command == 'plan':
            print(json.dumps(plan_roster(ROOT, args.org, args.snapshot), ensure_ascii=True, indent=2))
            return 0
        bundle = load_snapshot(args.manifest, require_fresh=False, allow_partial=True)
        report = {'mode': 'offline_replay', 'verified_current': False,
                  'run_id': bundle['run_id'], 'company': bundle['company'],
                  'org_id': bundle['org_id'], 'observed_at': bundle['observed_at'],
                  'status': bundle['status'], 'coverage': bundle['coverage'],
                  'failures': bundle['failures'], 'pages': [
                      {'url': p['url'], 'fetched_at': p['fetched_at'], 'sha256': p['sha256'],
                       'chunks': [{k: v for k, v in c.items() if k != 'content'}
                                  for c in chunk_text(p['content'])]} for p in bundle['pages']]}
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0 if bundle['status'] == 'fetched' and not bundle['failures'] else 2
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
