"""Refresh derived JSON caches from PocketBase; optionally publish only site_datasets."""
import argparse
from pathlib import Path
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish',action='store_true',help='Update derived site_datasets only')
    args=parser.parse_args()
    for script in ('build_data.py','scripts/build_relationships.py','scripts/build_relationship_shards.py','scripts/build_succession.py','scripts/build_pathways.py','scripts/build_leader_moves.py'):
        subprocess.run([sys.executable,str(ROOT/script)],cwd=ROOT,check=True)
    if args.publish:
        from talent_ingest.report_cache import publish
        print(publish(ROOT))

if __name__=='__main__':main()
