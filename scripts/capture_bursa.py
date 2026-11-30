"""Capture Bursa changes and report PDFs through Camofox, then verify and evaluate with Jev.

Requires a running Camofox REST service, pdftotext for reports, and TYPESAFE_API_KEY
in the environment for Jev. Unscored or flagged candidates remain held for review.
No PocketBase connection, approval, or canonical writes occur.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from talent_ingest.bursa import EvidenceStore, capture, validate_query
from talent_ingest.camofox_bursa import CamofoxBrowser
from scripts.verify_enrichment import Sources, verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--companies',required=True,type=Path,help='JSON array: org_id, stock_code, company; optional aliases')
    parser.add_argument('--start',required=True,help='Inclusive announcement date YYYY-MM-DD')
    parser.add_argument('--end',required=True,help='Inclusive announcement date YYYY-MM-DD')
    parser.add_argument('--store',type=Path,default=ROOT/'var/bursa')
    parser.add_argument('--camofox-url',help='Defaults to CAMOFOX_BASE_URL or http://localhost:9377')
    parser.add_argument('--max-pages',type=int,default=10,help='Per company/category; hitting the limit returns partial')
    parser.add_argument('--refresh',action='store_true',help='Recapture filings instead of resuming hash-checked evidence')
    args = parser.parse_args(argv)
    companies = json.loads(args.companies.read_text(encoding='utf-8-sig'))
    if not isinstance(companies,list) or not companies: parser.error('companies must be a nonempty JSON array')
    for company in companies: validate_query(company,args.start,args.end,args.max_pages)
    browser = CamofoxBrowser(args.camofox_url)
    store = EvidenceStore(args.store)
    failed = False
    for company in companies:
        print(f"Capturing {company['company']} ({company['stock_code']})",flush=True)
        result = capture(browser,store,company,args.start,args.end,args.max_pages,args.refresh)
        run = Path(result['run_path'])
        totals,_,verified = verify(run.with_name('candidates.jsonl'),Sources(bursa_store=args.store))
        print(json.dumps({'org_id':company['org_id'],'status':result['status'],
                          'filings':len(result['filings']),'verification':totals,'verified_path':str(verified),
                          'run_path':str(run),'failures':result['failures']},ensure_ascii=False),flush=True)
        failed |= result['status'] != 'captured'
    return 2 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
