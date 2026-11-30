"""Create a private, read-only migration inventory from an explicit PB snapshot."""
import argparse
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.migration import load_historical_snapshot, save_bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True)
    parser.add_argument('--output', required=True, help='Private directory under var/relational_migration')
    args = parser.parse_args()
    output = Path(args.output).resolve()
    if not output.is_relative_to(ROOT / 'var' / 'relational_migration'):
        parser.error('output must remain under private var/relational_migration')
    try:
        result = save_bundle(load_historical_snapshot(args.snapshot), output)
    except (ValueError, OSError) as exc:
        parser.exit(2, str(exc) + '\n')
    print(json.dumps({'manifest': str(output / 'manifest.json'), **result['summary']}))


if __name__ == '__main__':
    main()
