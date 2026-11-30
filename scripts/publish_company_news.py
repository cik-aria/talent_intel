"""Publish the company newsroom headlines as the private 'company_news' dataset.

Reads the JSON built by build_company_news.py (and tagged by tag_company_news.py) and creates or
replaces the one site_datasets record with key 'company_news'. The record is readable only by
signed-in users, like the other report datasets. Nothing else is touched.

Usage:
    python scripts/publish_company_news.py var/company_news.json --pb http://127.0.0.1:8090 --env /root/talent_pipeline/.env
"""
import argparse
import json
import sys
from pathlib import Path

import requests
from dotenv import dotenv_values

KEY = 'company_news'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('data', type=Path)
    ap.add_argument('--pb', required=True)
    ap.add_argument('--env', required=True, help='.env holding PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD')
    args = ap.parse_args(argv)
    payload = json.loads(args.data.read_text(encoding='utf-8'))
    env = dotenv_values(args.env)
    base = args.pb.rstrip('/')
    token = requests.post(base + '/api/admins/auth-with-password', json={'identity': env['PB_ADMIN_EMAIL'], 'password': env['PB_ADMIN_PASSWORD']}, timeout=30)
    token.raise_for_status()
    headers = {'Authorization': token.json()['token']}
    existing = requests.get(f'{base}/api/collections/site_datasets/records', headers=headers, timeout=30,
                            params={'filter': f'key="{KEY}"', 'perPage': 1}).json()['items']
    if existing:
        r = requests.patch(f"{base}/api/collections/site_datasets/records/{existing[0]['id']}", headers=headers, json={'payload': payload}, timeout=120)
    else:
        r = requests.post(f'{base}/api/collections/site_datasets/records', headers=headers, json={'key': KEY, 'payload': payload}, timeout=120)
    r.raise_for_status()
    ok = sum(1 for v in payload.values() if v.get('status') == 'ok')
    print(f"published {KEY}: {len(payload)} companies, {ok} with headlines ({'replaced' if existing else 'created'})")


if __name__ == '__main__':
    sys.exit(main())
