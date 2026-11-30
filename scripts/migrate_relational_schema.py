"""Rehearse additive relational schema on an explicitly marked local PB sandbox."""
import argparse
import json
import os
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.relational_schema import SandboxClient, migrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--apply', action='store_true', help='Default is dry-run; isolated marked loopback only')
    args = parser.parse_args()
    token = os.getenv('TALENT_MIGRATION_ADMIN_TOKEN')
    if not token:
        parser.error('TALENT_MIGRATION_ADMIN_TOKEN is required; never falls back to production .env')
    try:
        print(json.dumps(migrate(SandboxClient(args.url, token), dry_run=not args.apply)))
    except (ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__': main()
