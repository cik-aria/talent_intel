"""Verify captured ETL and load passing rows automatically into PocketBase."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from talent_ingest.automated_etl import run

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review',required=True,type=Path,help='Machine-generated identity reconciliation JSON')
    parser.add_argument('--verify-only',action='store_true')
    args=parser.parse_args(argv)
    result=run(args.review,verify_only=args.verify_only)
    print(json.dumps(result,indent=2))
    return 3 if result['status']=='retry_required' else 4 if result.get('held') or result.get('any_held') else 0

if __name__=='__main__':sys.exit(main())
