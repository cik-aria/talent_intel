"""Additive PB 0.22 shadow-schema tooling, restricted to marked loopback sandboxes."""
from copy import deepcopy
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
import requests

ROOT = Path(__file__).resolve().parents[1]
RULES = ('listRule', 'viewRule', 'createRule', 'updateRule', 'deleteRule')


def require_loopback(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1') or
            parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('migration requires an explicit credential-free loopback HTTP origin')


def load_contract():
    data = json.loads((ROOT / 'config' / 'relational_schema.json').read_text(encoding='utf-8'))
    validate_contract(data)
    return data


def validate_contract(contract):
    if contract.get('phase') != 'shadow' or contract.get('authority') != 'legacy_until_explicit_cutover':
        raise ValueError('shadow-only contract required')
    collections = contract['collections']
    for name, spec in collections.items():
        names = [f['name'] for f in spec['fields']]
        if len(set(names)) != len(names):
            raise ValueError('duplicate field: ' + name)
        for field in spec['fields']:
            if field['type'] == 'relation':
                if field.get('target') not in collections or field.get('options', {}).get('cascadeDelete') is not False:
                    raise ValueError('invalid relation contract: ' + name + '.' + field['name'])
    if any(contract['new_collection_rules'].get(k) is not None for k in RULES):
        raise ValueError('shadow collections must remain admin-only')


def materialize(field, ids):
    result = deepcopy(field)
    target = result.pop('target', None)
    if target:
        result.setdefault('options', {})['collectionId'] = ids[target]
    return result


def index_signature(sql):
    # Normalise identifier quoting/spacing while keeping SQL string literals exact.
    pieces = re.split(r"('(?:''|[^'])*')", sql)
    return ''.join(piece if i % 2 else re.sub(r'[\s\"`\[\];]', '', piece).lower()
                   for i, piece in enumerate(pieces))


def merge_collection(existing, specification, ids):
    result = deepcopy(existing)
    fields = {f['name']: f for f in result['schema']}
    for proposed in specification['fields']:
        required = materialize(proposed, ids)
        current = fields.get(required['name'])
        if current is None:
            result['schema'].append(required)
            continue
        if current['type'] != required['type']:
            raise ValueError('incompatible field type: ' + existing['name'] + '.' + required['name'])
        if required['type'] == 'relation':
            for key in ('collectionId', 'cascadeDelete', 'maxSelect'):
                if current.get('options', {}).get(key) != required['options'].get(key):
                    raise ValueError('incompatible relation: ' + existing['name'] + '.' + required['name'])
        if required['type'] == 'select':
            if current.get('options', {}).get('maxSelect') != required['options'].get('maxSelect'):
                raise ValueError('incompatible select cardinality: ' + existing['name'] + '.' + required['name'])
            if not set(required['options']['values']) <= set(current.get('options', {}).get('values', [])):
                raise ValueError('incompatible select values: ' + existing['name'] + '.' + required['name'])
    result['indexes'] = list(existing.get('indexes') or [])
    for index in specification.get('indexes', []):
        if index_signature(index) not in {index_signature(x) for x in result['indexes']}:
            result['indexes'].append(index)
    return result


class SandboxClient:
    def __init__(self, url, token):
        require_loopback(url)
        self.url = url.rstrip('/')
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers['Authorization'] = 'Bearer ' + token

    def request(self, method, path, body=None, allow_missing=False):
        response = self.session.request(method, self.url + path, json=body, timeout=60, allow_redirects=False)
        if allow_missing and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f'PocketBase {method} {path}: HTTP {response.status_code}; validation={response.json().get("data", {})}; re-read state before retrying writes')
        return response.json()

    def assert_sandbox(self):
        data = self.request('GET', '/api/collections/talent_migration_sandbox/records?perPage=2')
        if len(data['items']) != 1 or data['items'][0].get('purpose') != 'relational-shadow-only':
            raise ValueError('missing isolated migration sandbox marker')

    def collection(self, name):
        return self.request('GET', '/api/collections/' + name, allow_missing=True)

    def records(self, name):
        rows = []
        page = 1
        while True:
            data = self.request('GET', f'/api/collections/{name}/records?perPage=500&page={page}&sort=id')
            rows.extend(data['items'])
            if page >= data['totalPages']:
                return rows
            page += 1


def migrate(client, dry_run=True):
    client.assert_sandbox()
    contract = load_contract()
    specifications = contract['collections']
    existing = {name: client.collection(name) for name in specifications}
    for name, spec in specifications.items():
        if spec.get('existing') and existing[name] is None:
            raise ValueError('required existing collection missing: ' + name)
        if existing[name] and not spec.get('existing'):
            if any(existing[name].get(k) is not None for k in RULES):
                raise ValueError('unexpected non-private shadow collection: ' + name)
    ids = {n: c['id'] if c else 'pending_' + n for n, c in existing.items()}
    # Validate every known field before the first mutation, including types on base collections.
    for name, current in existing.items():
        if current:
            merge_collection(current, specifications[name], ids)
    actions = []
    for name, spec in specifications.items():
        if existing[name] is None:
            actions.append('create:' + name)
            payload = {'name': name, 'type': 'base', 'schema': [f for f in spec['fields'] if f['type'] != 'relation'],
                       'indexes': spec.get('indexes', []), **contract['new_collection_rules']}
            if dry_run:
                existing[name] = {**payload, 'id': ids[name]}
            else:
                created = client.request('POST', '/api/collections', payload)
                existing[name] = created
                ids[name] = created['id']
    for name, spec in specifications.items():
        current = existing[name]
        merged = merge_collection(current, spec, ids)
        if merged != current:
            actions.append('extend:' + name)
            if not dry_run:
                client.request('PATCH', '/api/collections/' + current['id'], merged)
    return {'dry_run': dry_run, 'authority_mode': 'legacy', 'actions': actions}
