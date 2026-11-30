"""Build the disposable report cache from PocketBase, never from ETL/local profiles.

Two explicit sources, never mixed and never defaulted into each other:
  --snapshot / live refresh   legacy people.roles-based cache (pre-cutover authority)
  --relational --pb-url       relational-v2 cache: roles derived from person_history
The output's _cache.report_model states which was used.
"""
import argparse
import os
from pathlib import Path
from talent_ingest.pocketbase import refresh, load_snapshot, report_data
from talent_ingest.artifacts import atomic_json

ROOT=Path(__file__).resolve().parent

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--snapshot',type=Path,help='Use a verified fresh PocketBase snapshot instead of refreshing')
    parser.add_argument('--relational',action='store_true',help='Derive roles from person_history via the relational read model')
    parser.add_argument('--pb-url',help='Loopback PocketBase origin for --relational; token from TALENT_PB_TOKEN')
    parser.add_argument('--output',type=Path,default=ROOT/'var'/'report_cache'/'data.json')
    args=parser.parse_args(argv)
    # Pages still invokes this legacy build command, but public/ is already static.
    # Reporting data is refreshed separately on the backend and fetched after login.
    if os.getenv('CF_PAGES') == '1':
        print('Cloudflare Pages: static public/ ready; report refresh is a backend operation.')
        return 0
    if args.relational:
        if args.snapshot or not args.pb_url:
            parser.error('--relational takes --pb-url and no --snapshot')
        token=os.getenv('TALENT_PB_TOKEN','')
        if not token:
            parser.error('set TALENT_PB_TOKEN (never pass a token as an argument)')
        from talent_ingest.relational_schema import SandboxClient
        from talent_ingest.read_model import acquire_snapshot
        from talent_ingest.relational_report import build_report
        output=build_report(acquire_snapshot(SandboxClient(args.pb_url,token)))
    else:
        snapshot=load_snapshot(args.snapshot or refresh())
        output=report_data(snapshot)
    atomic_json(args.output,output)
    print(f"PocketBase -> report cache ({output['_cache'].get('report_model','legacy')}): {len(output['people'])} records, {args.output}")
    return 0

if __name__=='__main__':raise SystemExit(main())
