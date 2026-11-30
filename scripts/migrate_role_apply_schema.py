"""Add the role-apply revision field and audit collection to PocketBase.

Creates a unique idempotency-key index and preserves existing fields and
collections. The migration can be retried after partial application.
Back up the target database and check the selected connection before running."""
import argparse
import os
from pathlib import Path
import sys

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APPLY_AUDIT_SCHEMA = {
    "name": "apply_audit",
    "type": "base",
    "schema": [
        {"name": "idempotency_key", "type": "text", "required": True, "unique": True},
        {"name": "person_id", "type": "text", "required": True},
        {"name": "org_id", "type": "text", "required": True},
        {"name": "role_decision_ref", "type": "text", "required": True},
        {"name": "reviewer_id", "type": "text", "required": True},
        {"name": "operation", "type": "text", "required": True},
        {"name": "before", "type": "json", "options": {"maxSize": 200000}},
        {"name": "after", "type": "json", "options": {"maxSize": 200000}},
        {"name": "evidence_urls", "type": "json", "options": {"maxSize": 200000}},
        {"name": "base_revision", "type": "number"},
        {"name": "new_revision", "type": "number"},
        {"name": "outcome", "type": "text", "required": True},
        {"name": "error", "type": "text"},
        # Semantic fingerprint of the applied request; lets a replay distinguish a genuine retry
        # from an idempotency key reused for different content.
        {"name": "request_fingerprint", "type": "text"},
    ],
    "indexes": ["CREATE UNIQUE INDEX idx_apply_audit_idem ON apply_audit (idempotency_key)"],
    "listRule": '@request.auth.id != ""',
    "viewRule": '@request.auth.id != ""',
    "createRule": None,
    "updateRule": None,
    "deleteRule": None,
}

# Blocks a direct REST PATCH from setting the compare-and-swap counter. The hook writes through
# the DAO, which bypasses API rules, so it is unaffected. No existing tool in this repository
# writes `revision`, so this clause cannot break an existing writer.
HARDENED_PEOPLE_UPDATE_RULE_CLAUSE = '@request.data.revision:isset = false'


def _is_opaque_settle_race(response):
    """True only for the specific empty-error-body 400 this file retries.

    Reproduced empirically: issuing a second schema-mutating PATCH against the same collection
    immediately after a previous one (no pause) can fail with
    `400 {"code":400,"message":"Failed to update the collection.","data":{}}` even though the
    identical payload succeeds moments later given a short delay - consistent with PocketBase
    v0.22.21 returning the PATCH response before the previous change to the same collection has
    fully settled, though the exact internal mechanism was not directly inspected. A genuine
    validation error (bad field, duplicate name, invalid relation) always populates `data` with
    the specific field/reason; this failure's `data` is empty, which is the discriminator used to
    retry only the race, never a real error. Human-paced operator usage (migrate, then separately
    decide to roll back, then later re-run) essentially never hits this; it surfaces when
    schema-mutating calls run back-to-back at machine speed (e.g. a scripted rollback-then-
    remigrate, or this file's own test suite).
    """
    if response.status_code != 400:
        return False
    try:
        return response.json().get('data') == {}
    except ValueError:
        return False


def _patch_collection_with_settle_retry(url, headers, payload, retries=3, backoff_seconds=1.5):
    """PATCH a collection's schema, retrying only the opaque settle-race signature above."""
    import time
    last_response = None
    for attempt in range(retries):
        response = requests.patch(url, headers=headers, json=payload, timeout=30)
        if response.status_code == 200:
            return response
        last_response = response
        if not _is_opaque_settle_race(response) or attempt == retries - 1:
            break
        time.sleep(backoff_seconds)
    return last_response


def _committed_write_uncertain_error(action, response, url, headers, collection_name):
    """Build the error message for a failed collection PATCH - WITHOUT assuming nothing landed.

    A collection PATCH can return non-200 after the change has already been partially or fully
    applied (observed directly: a rollback PATCH returned 400 with an empty body, yet the field it
    was dropping was gone on the very next read). Raising a plain "failed" message here would tell
    the operator a write never happened when it may have - the same misleading-failure-on-a-
    committed-write mistake `talent_ingest/apply.py` was fixed to avoid for the apply route itself.
    So before raising, re-read the collection and report its ACTUAL current state rather than
    asserting the change did not take effect.
    """
    try:
        actual = requests.get(url.rstrip('/') + '/api/collections/' + collection_name,
                              headers=headers, timeout=20)
        if actual.status_code == 200:
            body = actual.json()
            landed = 'fields=' + str(sorted(f['name'] for f in body.get('schema', []))) + \
                     ', updateRule=' + repr(body.get('updateRule'))
        else:
            landed = 'could not re-read ' + collection_name + ' (HTTP ' + str(actual.status_code) + ')'
    except requests.exceptions.RequestException as e:
        landed = 'could not re-read ' + collection_name + ' (' + str(e) + ')'
    return (
        'failed to ' + action + ': HTTP ' + str(response.status_code) + ' ' + response.text +
        '\nThe change may have PARTLY OR FULLY LANDED despite this error - do not assume nothing '
        'happened. Current ' + collection_name + ' state: ' + landed +
        '\nIf this reports a duplicated field name or a POPULATED error body, a previous '
        'collection update probably failed part-way and left the stored schema and the underlying '
        'table out of step; compare the state above against the actual table before retrying.\n'
        'If the error body was EMPTY ("data":{}), this was already retried automatically and still '
        'failed: PocketBase v0.22.21 can briefly return a schema PATCH before a previous one '
        'against the same collection has settled. Wait a few seconds and run this script again - '
        're-running is safe and idempotent regardless of what landed above.')


def authenticate(url, email, password):
    for endpoint in ('/api/collections/_superusers/auth-with-password', '/api/admins/auth-with-password'):
        response = requests.post(url.rstrip('/') + endpoint, json={'identity': email, 'password': password}, timeout=20)
        if response.status_code == 200:
            return response.json()['token']
        if response.status_code not in (404, 405):
            break
    raise RuntimeError('PocketBase authentication failed; no fallback')


def plan(url, token, harden_people_rule=False):
    headers = {'Authorization': 'Bearer ' + token}
    actions = []
    people = requests.get(url.rstrip('/') + '/api/collections/people', headers=headers, timeout=20)
    people.raise_for_status()
    people_schema = people.json()
    if not any(f['name'] == 'revision' for f in people_schema['schema']):
        actions.append(('add_field', 'people.revision'))
    if harden_people_rule and HARDENED_PEOPLE_UPDATE_RULE_CLAUSE not in (people_schema.get('updateRule') or ''):
        actions.append(('harden_rule', 'people.updateRule += ' + HARDENED_PEOPLE_UPDATE_RULE_CLAUSE))

    audit = requests.get(url.rstrip('/') + '/api/collections/apply_audit', headers=headers, timeout=20)
    audit_schema = audit.json() if audit.status_code == 200 else None
    if audit_schema is None:
        actions.append(('create_collection', 'apply_audit'))
    else:
        # Reconcile a collection created by an earlier version of this migration rather than
        # silently leaving a required field missing.
        present = {f['name'] for f in audit_schema['schema']}
        for field in APPLY_AUDIT_SCHEMA['schema']:
            if field['name'] not in present:
                actions.append(('add_audit_field', 'apply_audit.' + field['name']))
    return actions, people_schema, audit_schema


def apply_migration(url, token, dry_run, harden_people_rule=False):
    headers = {'Authorization': 'Bearer ' + token}
    actions, people_schema, audit_schema = plan(url, token, harden_people_rule)
    if dry_run:
        return {'dry_run': True, 'actions': [a[1] for a in actions]}
    applied = []
    people_dirty = False
    for kind, label in actions:
        if kind == 'add_field':
            people_schema['schema'].append({
                'name': 'revision', 'type': 'number',
                'options': {'min': None, 'max': None, 'noDecimal': True},
            })
            people_dirty = True
            applied.append(label)
        elif kind == 'harden_rule':
            existing = (people_schema.get('updateRule') or '').strip()
            people_schema['updateRule'] = (
                '(' + existing + ') && ' + HARDENED_PEOPLE_UPDATE_RULE_CLAUSE
                if existing else HARDENED_PEOPLE_UPDATE_RULE_CLAUSE)
            people_dirty = True
            applied.append(label)
        elif kind == 'create_collection':
            response = requests.post(url.rstrip('/') + '/api/collections', headers=headers,
                                      json=APPLY_AUDIT_SCHEMA, timeout=30)
            if response.status_code != 200:
                raise RuntimeError('failed to create apply_audit: HTTP ' + str(response.status_code) + ' ' + response.text)
            applied.append(label)
        elif kind == 'add_audit_field':
            name = label.split('.', 1)[1]
            field = next(f for f in APPLY_AUDIT_SCHEMA['schema'] if f['name'] == name)
            audit_schema['schema'].append(field)
            response = _patch_collection_with_settle_retry(
                url.rstrip('/') + '/api/collections/apply_audit', headers, audit_schema)
            if response.status_code != 200:
                raise RuntimeError(_committed_write_uncertain_error(
                    'add ' + label, response, url, headers, 'apply_audit'))
            applied.append(label)
    if people_dirty:
        response = _patch_collection_with_settle_retry(
            url.rstrip('/') + '/api/collections/people', headers, people_schema)
        if response.status_code != 200:
            raise RuntimeError(_committed_write_uncertain_error(
                'update people collection', response, url, headers, 'people'))
    return {'dry_run': False, 'applied': applied,
            'already_present': [] if actions else ['people.revision', 'apply_audit']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--harden-people-rule', action='store_true',
                        help='also deny direct REST writes to people.revision (recommended; '
                             'the hook writes through the DAO and is unaffected)')
    parser.add_argument('--url', default=os.getenv('POCKETBASE_URL', ''))
    parser.add_argument('--email', default=os.getenv('PB_ADMIN_EMAIL', ''))
    parser.add_argument('--password', default=os.getenv('PB_ADMIN_PASSWORD', ''))
    args = parser.parse_args(argv)
    if not args.url:
        from dotenv import load_dotenv
        load_dotenv(ROOT / '.env', override=False)
        args.url = args.url or os.getenv('POCKETBASE_URL', '')
        args.email = args.email or os.getenv('PB_ADMIN_EMAIL', '')
        args.password = args.password or os.getenv('PB_ADMIN_PASSWORD', '')
    if not args.url or not args.email or not args.password:
        raise SystemExit('POCKETBASE_URL, PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD are required')
    token = authenticate(args.url, args.email, args.password)
    import json
    print(json.dumps(apply_migration(args.url, token, args.dry_run, args.harden_people_rule), indent=2))


if __name__ == '__main__':
    main()
