"""Local-only preparation of the private PocketBase service-actor auth schema.

This module never creates actors, credentials, or a production connection.
"""

from copy import deepcopy
import hashlib
import json

from .relational_schema import require_loopback


COLLECTION = 'pipeline_services'
RULES = ('listRule', 'viewRule', 'createRule', 'updateRule', 'deleteRule')
FIELDS = (('enabled', 'bool'), ('capability', 'text'), ('company_scope', 'text'))
CONTRACT = 'service-actor-schema:v1'


class ActorSchemaError(ValueError):
    """The target or its current auth schema is unsafe to prepare."""


def _require_local_target(client, target):
    if target != COLLECTION:
        raise ActorSchemaError('explicit pipeline_services target required')
    require_loopback(client.url)
    client.assert_sandbox()


def _fingerprint(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False,
                     separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _inspect(current):
    if current is None:
        return 'create', [name for name, _ in FIELDS]
    if not isinstance(current, dict) or current.get('name') != COLLECTION or current.get('type') != 'auth':
        raise ActorSchemaError('pipeline_services must be an auth collection')
    if any(current.get(rule) is not None for rule in RULES):
        raise ActorSchemaError('pipeline_services must have private rules')
    options = current.get('options')
    if not isinstance(options, dict) or not (
            options.get('allowEmailAuth') is True or
            options.get('allowUsernameAuth') is True):
        raise ActorSchemaError('pipeline_services requires password authentication')
    schema = current.get('schema')
    if not isinstance(schema, list) or any(not isinstance(field, dict) for field in schema):
        raise ActorSchemaError('invalid actor auth schema')
    by_name = {}
    for field in schema:
        name = field.get('name')
        if not isinstance(name, str) or name in by_name:
            raise ActorSchemaError('duplicate or invalid actor field')
        by_name[name] = field
    missing = []
    for name, kind in FIELDS:
        field = by_name.get(name)
        if field is None:
            missing.append(name)
        elif field.get('type') != kind or field.get('required', False) is not False:
            raise ActorSchemaError('incompatible actor field: ' + name)
    return ('extend' if missing else 'noop'), missing


def plan_service_actor_schema(client, *, target):
    """Read only: inspect one explicit, private, loopback PB auth collection."""
    _require_local_target(client, target)
    current = client.collection(COLLECTION)
    action, missing = _inspect(current)
    return {'contract': CONTRACT, 'target': COLLECTION, 'action': action,
            'collection_id': current['id'] if current else None,
            'before_sha256': _fingerprint(current), 'missing_fields': missing}


def apply_service_actor_schema(client, plan, *, target):
    """Apply a fresh local plan; preserve existing auth options and actor records."""
    _require_local_target(client, target)
    fresh = plan_service_actor_schema(client, target=target)
    if not isinstance(plan, dict) or plan != fresh:
        raise ActorSchemaError('stale or invalid actor schema plan')
    action = fresh['action']
    if action == 'create':
        payload = {'name': COLLECTION, 'type': 'auth',
                   'schema': [{'name': name, 'type': kind} for name, kind in FIELDS],
                   'options': {'allowEmailAuth': True, 'allowUsernameAuth': False,
                               'minPasswordLength': 8},
                   **{rule: None for rule in RULES}}
        client.request('POST', '/api/collections', payload)
    elif action == 'extend':
        current = client.collection(COLLECTION)
        merged = deepcopy(current['schema'])
        kinds = dict(FIELDS)
        merged.extend({'name': name, 'type': kinds[name]} for name in fresh['missing_fields'])
        # A schema-only PATCH leaves auth options, rules and actor records intact.
        client.request('PATCH', '/api/collections/' + fresh['collection_id'],
                       {'schema': merged})
    after = plan_service_actor_schema(client, target=target)
    if after['action'] != 'noop':
        raise ActorSchemaError('actor schema did not reach required private shape')
    return {'action': action, 'collection_id': after['collection_id'],
            'contract': CONTRACT}
