"""Test named-user manual corrections against disposable PocketBase databases."""
import copy
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import requests

from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import path_for
from tests.relational_fixture import Fixture

ROOT = Path(__file__).resolve().parents[1]
ROUTE = "/api/talent/v2/manual-edit"


class ManualEditorContractTests(unittest.TestCase):
    def setUp(self):
        self.pb = Fixture(hooks=ROOT / "pb_hooks/talent_entity_apply.pb.js")
        self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed([
            {"name": "full_name", "type": "text"},
            {"name": "roles", "type": "json", "options": {"maxSize": 1000000}},
        ], [{"full_name": "Jane Tan", "roles": []}])
        migrate(self.pb.client, dry_run=False)
        # Seed legacy fixture rows under an explicit pre-cutover mode. A migrated
        # database with no state record now denies canonical REST mutation.
        self.pb.client.request("POST", path_for("entity_write_state"),
                               {"id": "v2state00000001", "mode": "legacy", "generation": 0})
        self.person, self.company = people[0], orgs[0]
        users = self.pb.client.request("GET", "/api/collections/users")
        self.pb.client.request("PATCH", "/api/collections/users", {
            "schema": [*users["schema"], {"name": "role", "type": "text"}],
            "listRule": None, "viewRule": None, "createRule": None,
            "updateRule": None, "deleteRule": None,
        })
        self.admin = self._user("admin")
        self.viewer = self._user("user")
        self.history = self.pb.client.request("POST", path_for("person_history"), {
            "person": self.person["id"], "company": self.company["id"],
            "role_title": "Director", "role_title_raw": "Director",
            "role_category": "board", "appointment_status": "current",
            "verification_status": "verified", "last_verified_at": "2026-09-10T00:00:00Z", "revision": 0,
        })
        self.unrelated_history = self.pb.client.request("POST", path_for("person_history"), {
            "person": self.person["id"], "company": self.company["id"],
            "role_title": "Advisor", "appointment_status": "ended",
            "verification_status": "verified", "revision": 0,
        })
        self.source = self.pb.client.request("POST", path_for("sources"), {
            "source_kind": "web_capture", "capture_status": "fetched",
            "url_raw": "https://example.org/board", "url_canonical": "https://example.org/board",
            "publisher": "Synthetic company", "fetched_at": "2026-09-10T00:00:00Z",
        })
        self.evidence = self.pb.client.request("POST", path_for("record_evidence"), {
            "source": self.source["id"], "person": self.person["id"],
            "field_path": "full_name", "raw_value": "Jane Tan", "quote": "Jane Tan",
            "quote_start": 0, "quote_end": 8, "claim_status": "supports",
            "observed_at": "2026-09-10T00:00:00Z", "fact_kind": "current",
        })
        self.fact = self.pb.client.request("POST", path_for("fact_verifications"), {
            "person": self.person["id"], "field_key": "full_name", "evidence": self.evidence["id"],
            "verified_at": "2026-09-10T00:00:00Z", "outcome": "confirmed", "fact_kind": "current",
        })
        self.pb.client.request("POST", "/api/collections", {
            "name": "maintenance_queue", "type": "base",
            "schema": [{"name": "action", "type": "text"}],
            "listRule": None, "viewRule": None, "createRule": None,
            "updateRule": None, "deleteRule": None,
        })
        if hasattr(self, "seed_before_v2"):
            self.seed_before_v2()
        self.pb.client.request("PATCH", path_for("entity_write_state", "v2state00000001"),
                               {"mode": "v2_rehearsal"})

    def _user(self, role):
        email = f"manual-{role}-{uuid4().hex[:8]}@example.org"
        password = "Fixture-Manual-123"
        row = self.pb.client.request("POST", path_for("users"), {
            "email": email, "password": password, "passwordConfirm": password, "role": role,
        })
        response = requests.post(self.pb.url + "/api/collections/users/auth-with-password",
                                 json={"identity": email, "password": password}, timeout=5)
        response.raise_for_status()
        return {"id": row["id"], "token": response.json()["token"]}

    def body(self, *, collection="people", target=None, fields=None, revision=0,
             operation_key=None, reason="Reviewed manual correction"):
        return {"version": "manual-edit:v1", "operation_key": operation_key or uuid4().hex,
                "collection": collection, "target": target or self.person["id"],
                "expected_revision": revision, "fields": fields or {"full_name": "Jane Tan Updated"},
                "reason": reason}

    def post(self, body, actor=None):
        actor = actor or self.admin
        headers = {"Authorization": "Bearer " + actor["token"]} if actor else {}
        return requests.post(self.pb.url + ROUTE, headers=headers, json=body, timeout=10)

    def row(self, collection, identifier):
        return self.pb.client.request("GET", path_for(collection, identifier))

    def test_named_admin_person_correction_is_revisioned_and_audited_without_evidence_mutation(self):
        before_evidence = copy.deepcopy(self.pb.client.records("record_evidence"))
        before_facts = copy.deepcopy(self.pb.client.records("fact_verifications"))
        before_org = self.row("organisations", self.company["id"])
        before_unrelated = self.row("person_history", self.unrelated_history["id"])
        self.assertTrue(before_evidence)
        self.assertTrue(before_facts)
        body = self.body()
        response = self.post(body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "outcome": "applied", "target_id": self.person["id"], "collection": "people",
            "revision": 1, "operation_key": body["operation_key"],
        })
        person = self.row("people", self.person["id"])
        self.assertEqual(person["full_name"], "Jane Tan Updated")
        self.assertTrue(person["is_manually_edited"])
        self.assertEqual(person["revision"], 1)
        audits = self.pb.client.records("entity_apply_audit")
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["id"], hashlib.sha256(("manual:" + body["operation_key"]).encode()).hexdigest()[:15])
        self.assertEqual(audits[0]["operation_key"], "manual:" + body["operation_key"])
        self.assertEqual(audits[0]["actor"], "users:" + self.admin["id"])
        self.assertEqual(json.loads(audits[0]["before_json"])["record"]["full_name"], "Jane Tan")
        self.assertEqual(json.loads(audits[0]["after_json"])["full_name"], "Jane Tan Updated")
        self.assertEqual(self.pb.client.records("record_evidence"), before_evidence)
        self.assertEqual(self.pb.client.records("fact_verifications"), before_facts)
        self.assertEqual(self.row("organisations", self.company["id"]), before_org)
        self.assertEqual(self.row("person_history", self.unrelated_history["id"]), before_unrelated)

    def test_optional_person_text_fields_persist_exact_values(self):
        body = self.body(fields={"honorifics": "Dato’", "nationality": "Malaysian"})
        response = self.post(body)
        self.assertEqual(response.status_code, 200, response.text)
        person = self.row("people", self.person["id"])
        self.assertEqual(person["honorifics"], "Dato’")
        self.assertEqual(person["nationality"], "Malaysian")
        self.assertEqual(person["revision"], 1)
        self.assertTrue(person["is_manually_edited"])
        audit = self.pb.client.records("entity_apply_audit")[0]
        before = json.loads(audit["before_json"])["record"]
        after = json.loads(audit["after_json"])
        self.assertEqual(before["honorifics"], "")
        self.assertEqual(before["nationality"], "")
        self.assertEqual(after["honorifics"], "Dato’")
        self.assertEqual(after["nationality"], "Malaysian")

    def test_missing_installed_optional_column_rejects_atomically(self):
        meta = self.pb.client.request("GET", "/api/collections/people")
        self.assertIn("nationality", {field["name"] for field in meta["schema"]})
        self.pb.client.request("PATCH", "/api/collections/people", {
            "schema": [field for field in meta["schema"] if field["name"] != "nationality"],
        })
        before = self.row("people", self.person["id"])
        audits = copy.deepcopy(self.pb.client.records("entity_apply_audit"))
        response = self.post(self.body(fields={"nationality": "Malaysian"}))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.row("people", self.person["id"]), before)
        self.assertEqual(self.pb.client.records("entity_apply_audit"), audits)

    def test_history_correction_uses_stable_id_and_marks_unverified(self):
        body = self.body(collection="person_history", target=self.history["id"],
                         fields={"role_title": "Senior Director"})
        before_evidence = copy.deepcopy(self.pb.client.records("record_evidence"))
        before_facts = copy.deepcopy(self.pb.client.records("fact_verifications"))
        before_unrelated = self.row("person_history", self.unrelated_history["id"])
        before_verified_at = self.row("person_history", self.history["id"])["last_verified_at"]
        response = self.post(body)
        self.assertEqual(response.status_code, 200, response.text)
        row = self.row("person_history", self.history["id"])
        self.assertEqual(row["role_title"], "Senior Director")
        self.assertEqual(row["revision"], 1)
        self.assertTrue(row["is_manually_edited"])
        self.assertEqual(row["verification_status"], "unverified")
        self.assertEqual(len(self.pb.client.records("person_history")), 2)
        self.assertEqual(row["last_verified_at"], before_verified_at)
        self.assertEqual(self.row("person_history", self.unrelated_history["id"]), before_unrelated)
        self.assertEqual(self.pb.client.records("record_evidence"), before_evidence)
        self.assertEqual(self.pb.client.records("fact_verifications"), before_facts)

    def test_read_epoch_advances_once_for_manual_commit(self):
        state_path = path_for("entity_write_state", "v2state00000001")
        def epoch():
            return self.pb.client.request("GET", state_path).get("read_epoch", 0)
        self.assertEqual(epoch(), 0)
        body = self.body()
        rejected = self.post({**body, "expected_revision": 7})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(epoch(), 0)
        first = self.post(body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(epoch(), 1)
        replay = self.post(copy.deepcopy(body))
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["outcome"], "already_applied")
        self.assertEqual(epoch(), 1)

    def test_audit_collision_rolls_back_manual_change_and_epoch(self):
        body = self.body()
        self.pb.client.request("POST", path_for("entity_apply_audit"), {
            "id": "auditblocker001", "operation_key": "manual:" + body["operation_key"],
        })
        before = self.row("people", self.person["id"])
        response = self.post(body)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.row("people", self.person["id"]), before)
        state = self.pb.client.request("GET", path_for("entity_write_state", "v2state00000001"))
        self.assertEqual(state["read_epoch"], 0)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)

    def test_exact_retry_and_lost_response_simulation_do_not_reapply(self):
        body = self.body()
        first = self.post(body)
        self.assertEqual(first.status_code, 200, first.text)
        # The response is discarded; the caller retries the identical key and body.
        second = self.post(copy.deepcopy(body))
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["outcome"], "already_applied")
        self.assertEqual(second.json()["revision"], 1)
        self.assertEqual(self.row("people", self.person["id"])["revision"], 1)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)
        changed = {**body, "fields": {"full_name": "Different"}}
        self.assertEqual(self.post(changed).status_code, 409)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)

    def test_concurrent_writers_have_one_cas_winner(self):
        first = self.body(fields={"full_name": "Jane A"})
        second = self.body(fields={"full_name": "Jane B"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.post, (first, second)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
        self.assertEqual(self.row("people", self.person["id"])["revision"], 1)
        self.assertEqual(len(self.pb.client.records("entity_apply_audit")), 1)

    def test_auth_roles_and_frozen_mode_fail_closed(self):
        body = self.body()
        self.assertEqual(requests.post(self.pb.url + ROUTE, json=body, timeout=5).status_code, 401)
        self.assertEqual(self.post(body, self.viewer).status_code, 403)
        headers = {"Authorization": "Bearer " + self.pb.token}
        self.assertIn(requests.post(self.pb.url + ROUTE, headers=headers, json=body, timeout=5).status_code, (401, 403))
        self.pb.client.request("PATCH", path_for("entity_write_state", "v2state00000001"), {"mode": "frozen"})
        self.assertIn(self.post(body).status_code, (400, 403, 409))
        self.assertEqual(self.row("people", self.person["id"])["full_name"], "Jane Tan")
        self.assertEqual(self.pb.client.records("entity_apply_audit"), [])

    def test_unsupported_fields_no_op_whitespace_and_stale_revision_reject_without_writes(self):
        base = self.body()
        cases = [
            {**base, "fields": {"roles": []}},
            {**base, "fields": {"risk_level": "Low"}},
            {**base, "fields": {"photo_url": "https://example.org/photo.jpg"}},
            {**base, "fields": {"full_name": "   "}},
            {**base, "fields": {"full_name": "Jane Tan"}},
            {**base, "expected_revision": 1},
            {**base, "extra": "forged"},
        ]
        for value in cases:
            with self.subTest(value=value):
                response = self.post(value)
                self.assertIn(response.status_code, (400, 409), response.text)
                self.assertEqual(self.row("people", self.person["id"])["full_name"], "Jane Tan")
                self.assertEqual(self.pb.client.records("entity_apply_audit"), [])

    def test_legacy_direct_rest_writes_are_blocked(self):
        path = self.pb.url + path_for("people", self.person["id"])
        headers = {"Authorization": "Bearer " + self.pb.token}
        self.assertIn(requests.patch(path, headers=headers, json={"roles": []}, timeout=5).status_code, (400, 403, 404))
        self.assertIn(requests.delete(path, headers=headers, timeout=5).status_code, (400, 403, 404))
        self.assertIn(requests.post(self.pb.url + path_for("people"), headers=headers,
                                    json={"full_name": "Forged"}, timeout=5).status_code, (400, 403, 404))
        self.assertEqual(self.row("people", self.person["id"])["full_name"], "Jane Tan")
        self.assertEqual(len(self.pb.client.records("people")), 1)
        queue = self.pb.url + path_for("maintenance_queue")
        self.assertIn(requests.post(queue, headers=headers,
                                    json={"action": "merge"}, timeout=5).status_code,
                      (400, 403, 404))
        self.assertEqual(self.pb.client.records("maintenance_queue"), [])


if __name__ == "__main__":
    unittest.main()
