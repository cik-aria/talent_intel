"""Backfill or verify an immutable manifest in a marked local shadow database only."""
import argparse
import json
import os
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.migration import backfill, load_historical_snapshot, verify_backfill
from talent_ingest.relational_schema import SandboxClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--bundle', required=True)
    parser.add_argument('--apply', action='store_true', help='Without this flag, verify existing shadow data only')
    args = parser.parse_args()
    token = os.getenv('TALENT_MIGRATION_ADMIN_TOKEN')
    if not token: parser.error('TALENT_MIGRATION_ADMIN_TOKEN required; no production .env fallback')
    bundle = Path(args.bundle)
    snapshot = load_historical_snapshot(bundle / 'snapshot.json')
    manifest = json.loads((bundle / 'manifest.json').read_text(encoding='utf-8'))
    client = SandboxClient(args.url, token)
    if args.apply: print(json.dumps(backfill(client, manifest, snapshot)))
    print(json.dumps(verify_backfill(client, manifest, snapshot)))


if __name__ == '__main__': main()
