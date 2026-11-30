"""Additive PocketBase schema migration for board papers.

Creates the `board_papers` collection: one record per paper. The paper itself is the `data` json; `member_ids`
lists the profile ids on the paper so a profile can show "Appears in". Idempotent and additive: never changes
`people`, never edits or deletes an existing collection. A collection that already exists is left as it is.

Rules: any signed-in user may read; only an Admin may create, edit or delete, and only while the paper is a draft.
A final paper can no longer be changed through the API (it is frozen, as sent).

    python scripts/migrate_board_papers.py --dry-run --url ... --email ... --password ...
"""
import argparse
import json
import os
from pathlib import Path
import sys

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

READ = '@request.auth.id != ""'
ADMIN = '@request.auth.role = "admin"'

BOARD_PAPERS_SCHEMA = {
    "name": "board_papers",
    "type": "base",
    "schema": [
        {"name": "title", "type": "text", "required": True, "options": {"max": 200}},
        {"name": "role", "type": "text", "options": {"max": 200}},
        {"name": "organisation", "type": "text", "options": {"max": 200}},
        {"name": "status", "type": "text", "required": True, "options": {"pattern": "^(draft|final)$"}},
        {"name": "member_ids", "type": "text", "options": {"max": 2000}},
        {"name": "data", "type": "json", "options": {"maxSize": 1000000}},
        {"name": "finalised_at", "type": "text", "options": {"max": 40}},
        {"name": "created_by", "type": "text", "options": {"max": 200}},
    ],
    "indexes": ["CREATE INDEX idx_board_papers_status ON board_papers (status)"],
    "listRule": READ,
    "viewRule": READ,
    "createRule": ADMIN + ' && @request.data.status = "draft"',
    "updateRule": ADMIN + ' && status = "draft"',
    "deleteRule": ADMIN + ' && status = "draft"',
}


def authenticate(url, email, password):
    for endpoint in ('/api/collections/_superusers/auth-with-password', '/api/admins/auth-with-password'):
        response = requests.post(url.rstrip('/') + endpoint, json={'identity': email, 'password': password}, timeout=20)
        if response.status_code == 200:
            return response.json()['token']
        if response.status_code not in (404, 405):
            break
    raise RuntimeError('PocketBase authentication failed; no fallback')


def apply_migration(url, token, dry_run):
    headers = {'Authorization': 'Bearer ' + token}
    existing = requests.get(url.rstrip('/') + '/api/collections/board_papers', headers=headers, timeout=20)
    if existing.status_code == 200:
        return {'dry_run': dry_run, 'applied': [], 'already_present': ['board_papers']}
    if existing.status_code != 404:
        raise RuntimeError('could not read collections: HTTP ' + str(existing.status_code) + ' ' + existing.text)
    if dry_run:
        return {'dry_run': True, 'actions': ['create board_papers']}
    response = requests.post(url.rstrip('/') + '/api/collections', headers=headers, json=BOARD_PAPERS_SCHEMA, timeout=30)
    if response.status_code != 200:
        raise RuntimeError('failed to create board_papers: HTTP ' + str(response.status_code) + ' ' + response.text)
    return {'dry_run': False, 'applied': ['board_papers'], 'already_present': []}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--url', default=os.getenv('POCKETBASE_URL', ''))
    parser.add_argument('--email', default=os.getenv('PB_ADMIN_EMAIL', ''))
    parser.add_argument('--password', default=os.getenv('PB_ADMIN_PASSWORD', ''))
    args = parser.parse_args(argv)
    if not args.url or not args.email or not args.password:
        raise SystemExit('POCKETBASE_URL, PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD are required')
    token = authenticate(args.url, args.email, args.password)
    print(json.dumps(apply_migration(args.url, token, args.dry_run), indent=2))


if __name__ == '__main__':
    main()
