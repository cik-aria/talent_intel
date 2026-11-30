"""Disposable PB contract for source endpoint registration in v2 authority."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
import unittest
from uuid import uuid4

import requests

from relational_fixture import Fixture
from talent_ingest.entity_apply import ROOT
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for


class SourceRegistryWriterTests(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(hooks=ROOT / "pb_hooks/talent_entity_apply.pb.js")
        self.addCleanup(self.pb.close)
        _people, companies = self.pb.seed(
            [{"name": "full_name", "type": "text"}],
            [{"full_name": "Synthetic Person"}],
        )
        self.company = companies[0]
        self.other_company = self.pb.client.request("POST", path_for("organisations"), {
            "org_id": "ORG002", "name": "Another synthetic company"})
        migrate(self.pb.client, dry_run=False)
        self.pb.client.request("POST", path_for("entity_write_state"),
                               {"id": "v2state00000001", "mode": "v2_rehearsal",
                                "generation": 0})
        self.pb.client.request("POST", "/api/collections", {
            "name": "pipeline_services", "type": "auth",
            "schema": [{"name": "enabled", "type": "bool"},
                       {"name": "capability", "type": "text"},
                       {"name": "company_scope", "type": "text"}],
            "options": {"allowEmailAuth": True, "allowUsernameAuth": False,
                        "minPasswordLength": 8},
            "listRule": None, "viewRule": None, "createRule": None,
            "updateRule": None, "deleteRule": None,
        })
        self.actor = self.pb.client.request("POST", path_for("pipeline_services"), {
            "email": "source-writer@example.org", "password": "Fixture-Service-123",
            "passwordConfirm": "Fixture-Service-123", "enabled": True,
            "capability": "source_registry",
            "company_scope": self.company["id"],
        })
        login = requests.post(
            self.pb.url + "/api/collections/pipeline_services/auth-with-password",
            json={"identity": "source-writer@example.org", "password": "Fixture-Service-123"},
            timeout=5,
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.headers = {"Authorization": "Bearer " + login.json()["token"]}
        self.pb.client.request("PATCH", path_for("entity_write_state", "v2state00000001"),
                               {"mode": "relational_v2"})

    def payload(self):
        return {
            "version": "source-registry-create:v1",
            "operation_key": uuid4().hex,
            "expected_generation": self.pb.client.request(
                "GET", path_for("entity_write_state", "v2state00000001"))["generation"],
            "company": self.company["id"],
            "url": "https://example.org/leadership",
            "purpose": "leadership",
            "allowed_facts": ["role_title", "full_name"],
            "adapter_version": "synthetic:v1",
            "authority_class": "primary",
            "replaces": "",
            "discovery_scope": "",
        }

    def send(self, payload, headers=None):
        return requests.post(self.pb.url + "/api/talent/v2/register-source",
                             headers=headers or self.headers, json=payload, timeout=10)

    def test_register_pending_endpoint_once_with_audit_and_epoch(self):
        payload = self.payload()
        first = self.send(payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["outcome"], "created")
        rows = self.pb.client.records("source_registry")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company"], self.company["id"])
        self.assertEqual(rows[0]["usability"], "pending_verification")
        self.assertEqual(rows[0]["allowed_facts"], ["full_name", "role_title"])
        self.assertEqual(rows[0]["registry_key"], SourceRegistry.config_hash(rows[0]))
        self.assertEqual(rows[0]["id"], rows[0]["registry_key"][:15])
        self.assertEqual(self.pb.client.records("sources"), [])
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)
        state = self.pb.client.request("GET", path_for("entity_write_state", "v2state00000001"))
        self.assertEqual((state["read_epoch"], state["generation"]), (1, 2))
        retry = self.send(payload)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["outcome"], "already_applied")
        self.assertEqual(len(self.pb.client.records("source_registry")), 1)
        self.assertEqual(self.pb.client.request("GET", path_for(
            "entity_write_state", "v2state00000001"))["read_epoch"], 1)
        conflict = self.send({**payload, "url": "https://example.org/changed"})
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(len(self.pb.client.records("source_registry")), 1)

    def test_frozen_or_unscoped_actor_cannot_register(self):
        payload = self.payload()
        self.pb.client.request("PATCH", path_for("pipeline_services", self.actor["id"]),
                               {"capability": "other"})
        unscoped = self.send(payload)
        self.assertEqual(unscoped.status_code, 403, unscoped.text)
        self.pb.client.request("PATCH", path_for("pipeline_services", self.actor["id"]),
                               {"capability": "source_registry"})
        self.pb.client.request("PATCH", path_for("entity_write_state", "v2state00000001"),
                               {"mode": "frozen"})
        frozen = self.send(payload)
        self.assertEqual(frozen.status_code, 403, frozen.text)
        self.assertEqual(self.pb.client.records("source_registry"), [])
        self.assertEqual(self.pb.client.records("entity_apply_audit"), [])
        self.assertEqual(self.pb.client.request("GET", path_for(
            "entity_write_state", "v2state00000001"))["read_epoch"], 0)

    def test_actor_company_scope_rejects_other_company(self):
        payload = self.payload()
        payload["company"] = self.other_company["id"]
        rejected = self.send(payload)
        self.assertEqual(rejected.status_code, 403, rejected.text)
        self.assertEqual(self.pb.client.records("source_registry"), [])
        self.assertEqual(self.pb.client.request("GET", path_for(
            "entity_write_state", "v2state00000001"))["read_epoch"], 0)

    def test_identical_endpoint_recovery_with_new_operation_key(self):
        payload = self.payload()
        created = self.send(payload)
        self.assertEqual(created.status_code, 200, created.text)
        recovered = self.send({**payload, "operation_key": uuid4().hex})
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["outcome"], "already_registered")
        self.assertEqual(recovered.json()["registry_id"], created.json()["registry_id"])
        self.assertEqual(len(self.pb.client.records("source_registry")), 1)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 2)
        state = self.pb.client.request("GET", path_for("entity_write_state", "v2state00000001"))
        self.assertEqual((state["read_epoch"], state["generation"]), (1, 2))

    def test_replacement_must_belong_to_same_company(self):
        first = self.send(self.payload())
        self.assertEqual(first.status_code, 200, first.text)
        self.pb.client.request("PATCH", path_for("pipeline_services", self.actor["id"]),
                               {"company_scope": "*"})
        payload = self.payload()
        payload["company"] = self.other_company["id"]
        payload["replaces"] = first.json()["registry_id"]
        rejected = self.send(payload)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(rejected.json()["error"], "replacement_company_mismatch")
        self.assertEqual(len(self.pb.client.records("source_registry")), 1)
        self.assertEqual(self.pb.client.request("GET", path_for(
            "entity_write_state", "v2state00000001"))["read_epoch"], 1)

    def test_concurrent_registration_uses_one_generation_and_one_audit(self):
        first = self.payload()
        second = {**self.payload(), "url": "https://example.org/other"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.send, (first, second)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.assertEqual(len(self.pb.client.records("source_registry")), 1)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)
        state = self.pb.client.request("GET", path_for("entity_write_state", "v2state00000001"))
        self.assertEqual((state["read_epoch"], state["generation"]), (1, 2))

    def test_audit_collision_rolls_back_registry_and_epoch(self):
        payload = self.payload()
        audit_key = "source-registry:" + payload["operation_key"]
        self.pb.client.request("POST", path_for("entity_apply_audit"), {
            "id": hashlib.sha256(audit_key.encode()).hexdigest()[:15],
            "operation_key": audit_key, "actor": self.actor["id"],
            "payload_hash": "0" * 64,
        })
        rejected = self.send(payload)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(self.pb.client.records("source_registry"), [])
        state = self.pb.client.request("GET", path_for("entity_write_state", "v2state00000001"))
        self.assertEqual(state["read_epoch"], 0)
        self.assertEqual(state["generation"], 1)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)



if __name__ == "__main__":
    unittest.main()
