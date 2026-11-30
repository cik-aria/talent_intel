"""Private PB 0.22 auth-schema preparation; no actor provisioning."""
import os
import unittest
from pathlib import Path

import requests

from talent_ingest.service_actor_schema import (
    ActorSchemaError, apply_service_actor_schema, plan_service_actor_schema,
)


class FakeClient:
    url = 'http://127.0.0.1:8090'

    def __init__(self, collection=None):
        self.meta = collection
        self.writes = []

    def assert_sandbox(self):
        pass

    def collection(self, name):
        assert name == 'pipeline_services'
        return self.meta

    def request(self, method, path, body=None):
        self.writes.append((method, path, body))
        return {'id': 'actor_collection'}


def collection(*, fields=None, **changes):
    return {'id': 'actor_collection', 'name': 'pipeline_services', 'type': 'auth',
            'schema': fields or [], 'options': {'allowEmailAuth': True},
            'listRule': None, 'viewRule': None, 'createRule': None,
            'updateRule': None, 'deleteRule': None, **changes}


class ServiceActorSchemaUnitTests(unittest.TestCase):
    def test_plan_is_read_only_and_apply_requires_explicit_target(self):
        client = FakeClient()
        with self.assertRaises(ActorSchemaError):
            plan_service_actor_schema(client, target='users')
        plan = plan_service_actor_schema(client, target='pipeline_services')
        self.assertEqual(plan['action'], 'create')
        self.assertEqual(client.writes, [])
        with self.assertRaises(TypeError):
            apply_service_actor_schema(client, plan)
        self.assertEqual(client.writes, [])

    def test_incompatible_type_required_field_and_public_rule_fail_closed(self):
        cases = [collection(type='base'), collection(listRule=''),
                 collection(options={'allowEmailAuth': False,
                                     'allowUsernameAuth': False}),
                 collection(fields=[{'name': 'enabled', 'type': 'text'}]),
                 collection(fields=[{'name': 'company_scope', 'type': 'text',
                                     'required': True}])]
        for metadata in cases:
            with self.subTest(metadata=metadata):
                client = FakeClient(metadata)
                with self.assertRaises(ActorSchemaError):
                    plan_service_actor_schema(client, target='pipeline_services')
                self.assertEqual(client.writes, [])

    def test_existing_schema_adds_only_missing_fields_and_rejects_stale_plan(self):
        client = FakeClient(collection(fields=[{'id': 'f1', 'name': 'enabled',
                                                'type': 'bool', 'required': False},
                                               {'id': 'f2', 'name': 'note', 'type': 'text'}]))
        plan = plan_service_actor_schema(client, target='pipeline_services')
        self.assertEqual(plan['action'], 'extend')
        self.assertEqual(plan['missing_fields'], ['capability', 'company_scope'])
        client.meta['schema'].append({'id': 'f3', 'name': 'other', 'type': 'text'})
        with self.assertRaisesRegex(ActorSchemaError, 'stale'):
            apply_service_actor_schema(client, plan, target='pipeline_services')
        self.assertEqual(client.writes, [])

    def test_apply_rejects_nonlocal_or_unmarked_target(self):
        client = FakeClient()
        plan = plan_service_actor_schema(client, target='pipeline_services')
        client.url = 'https://example.org'
        with self.assertRaises(ValueError):
            apply_service_actor_schema(client, plan, target='pipeline_services')
        self.assertEqual(client.writes, [])


class ServiceActorSchemaPocketBaseTests(unittest.TestCase):
    def setUp(self):
        from relational_fixture import Fixture
        binary = os.getenv('TALENT_RELATIONAL_PB_BINARY')
        if not binary or not Path(binary).is_file():
            self.skipTest('disposable PocketBase 0.22.14 binary unavailable')
        self.pb = Fixture()
        self.addCleanup(self.pb.close)
        self.pb.seed([{'name': 'full_name', 'type': 'text'}],
                     [{'full_name': 'Synthetic Person'}])

    def test_create_private_auth_collection_then_idempotent_noop(self):
        plan = plan_service_actor_schema(self.pb.client, target='pipeline_services')
        self.assertEqual(plan['action'], 'create')
        applied = apply_service_actor_schema(self.pb.client, plan, target='pipeline_services')
        self.assertEqual(applied['action'], 'create')
        current = self.pb.client.collection('pipeline_services')
        self.assertEqual(current['type'], 'auth')
        self.assertTrue(all(current[rule] is None for rule in
                            ('listRule', 'viewRule', 'createRule', 'updateRule', 'deleteRule')))
        self.assertTrue({'enabled', 'capability', 'company_scope'} <=
                        {field['name'] for field in current['schema']})
        noop = plan_service_actor_schema(self.pb.client, target='pipeline_services')
        self.assertEqual(noop['action'], 'noop')
        self.assertEqual(apply_service_actor_schema(
            self.pb.client, noop, target='pipeline_services')['action'], 'noop')

    def test_additive_repair_preserves_actor_and_password_auth(self):
        self.pb.client.request('POST', '/api/collections', {
            'name': 'pipeline_services', 'type': 'auth',
            'schema': [{'name': 'enabled', 'type': 'bool'}],
            'options': {'allowEmailAuth': True, 'allowUsernameAuth': False,
                        'minPasswordLength': 8},
            'listRule': None, 'viewRule': None, 'createRule': None,
            'updateRule': None, 'deleteRule': None,
        })
        actor = self.pb.client.request('POST', '/api/collections/pipeline_services/records', {
            'email': 'service@example.org', 'password': 'Fixture-Service-123',
            'passwordConfirm': 'Fixture-Service-123', 'enabled': True,
        })
        before = self.pb.client.collection('pipeline_services')
        plan = plan_service_actor_schema(self.pb.client, target='pipeline_services')
        self.assertEqual(plan['action'], 'extend')
        apply_service_actor_schema(self.pb.client, plan, target='pipeline_services')
        after = self.pb.client.collection('pipeline_services')
        self.assertEqual(after['options'], before['options'])
        self.assertEqual(self.pb.client.request(
            'GET', '/api/collections/pipeline_services/records/' + actor['id'])['id'], actor['id'])
        login = requests.post(self.pb.url + '/api/collections/pipeline_services/auth-with-password',
                              json={'identity': 'service@example.org',
                                    'password': 'Fixture-Service-123'}, timeout=5)
        self.assertEqual(login.status_code, 200, login.text)


if __name__ == '__main__':
    unittest.main()
