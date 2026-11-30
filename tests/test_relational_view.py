import copy
import tempfile
import unittest
from pathlib import Path

from talent_ingest.cache_generation import publish_generation, read_latest
from talent_ingest.relational_view import build_relational_view


class RelationalViewTests(unittest.TestCase):
    def snapshot(self):
        return {
            "authority": "pocketbase-relational-v2",
            "organisations": [
                {"id": "org00000000001", "org_id": "ORG1", "name": "Alpha", "full_name": "Alpha Berhad", "website": "https://alpha.test", "parent_company": "org00000000002", "parent": "wrong", "secret": "drop"},
                {"id": "org00000000002", "org_id": "ORG2", "name": "Beta"},
            ],
            "people": [
                {"id": "per00000000001", "full_name": "Alice", "preferred_name": "Ali", "nationality": "Malaysian",
                 "languages": ["BM"], "roles": [{"company": "Wrong Name Join"}], "photo_url": "https://photo.test/a.jpg", "risk_notes": "drop"},
            ],
            "person_history": [
                {"id": "his00000000001", "person": "per00000000001", "company": "org00000000001", "role_title": "CEO", "appointment_status": "ended", "verification_status": "verified", "end_year": 2024, "legacy_payload": {"photo_url": "private", "source": ["legacy"]}, "legacy_payload_json": "{\"private\":true}", "photo_url": "private", "private_note": "drop"},
                {"id": "his00000000002", "person": "per00000000001", "company": "org00000000002", "role_title": "Director", "appointment_status": "future", "verification_status": "legacy_unverified", "start_year": 2028},
                {"id": "his00000000003", "person": "missingperson01", "company": "", "company_name_raw": "Alpha", "role_title_raw": "Advisor", "appointment_status": "uncertain", "verification_status": "legacy_unverified"},
            ],
        }

    def test_projection_uses_id_joins_preserves_history_and_reports_dangling(self):
        result = build_relational_view(self.snapshot())
        self.assertEqual("pocketbase-relational-v2", result["authority"])
        self.assertEqual(3, len(result["datasets"]["history"]))
        by_id = {r["id"]: r for r in result["datasets"]["history"]}
        self.assertEqual("resolved", by_id["his00000000001"]["person_relation_status"])
        self.assertEqual("unresolved", by_id["his00000000003"]["person_relation_status"])
        self.assertEqual("unresolved", by_id["his00000000003"]["company_relation_status"])
        self.assertEqual("not_asserted", by_id["his00000000001"]["freshness_status"])
        self.assertEqual("legacy_unverified", by_id["his00000000002"]["verification_status"])
        self.assertEqual(["his00000000003"], [d["history_id"] for d in result["datasets"]["diagnostics"] if d["kind"] == "dangling_person"])

    def test_order_is_irrelevant_but_history_only_change_invalidates_fingerprint(self):
        first = self.snapshot()
        reordered = copy.deepcopy(first)
        for key in ("organisations", "people", "person_history"):
            reordered[key].reverse()
        self.assertEqual(build_relational_view(first)["baseline_fingerprint"], build_relational_view(reordered)["baseline_fingerprint"])
        changed = copy.deepcopy(first)
        changed["person_history"][0]["end_year"] = 2025
        self.assertNotEqual(build_relational_view(first)["baseline_fingerprint"], build_relational_view(changed)["baseline_fingerprint"])

    def test_people_output_is_allowlisted_without_roles_or_photos(self):
        person = build_relational_view(self.snapshot())["datasets"]["people"][0]
        self.assertEqual({"id", "full_name", "preferred_name", "nationality", "languages"}, set(person))
        self.assertNotIn("roles", person)
        self.assertFalse(any("photo" in key for key in person))

    def test_missing_collection_wrong_authority_and_duplicate_ids_fail(self):
        missing = self.snapshot(); missing.pop("person_history")
        with self.assertRaisesRegex(ValueError, "explicit collections"):
            build_relational_view(missing)
        wrong = self.snapshot(); wrong["authority"] = "pocketbase"
        with self.assertRaisesRegex(ValueError, "relational-v2"):
            build_relational_view(wrong)
        duplicate = self.snapshot(); duplicate["people"].append(copy.deepcopy(duplicate["people"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate people id"):
            build_relational_view(duplicate)

    def test_history_allowlist_and_nested_outputs_do_not_alias_input(self):
        snapshot = self.snapshot()
        result = build_relational_view(snapshot)
        history = result["datasets"]["history"][0]
        self.assertNotIn("photo_url", history)
        self.assertNotIn("private_note", history)
        self.assertEqual("org00000000002", result["datasets"]["organisations"][0]["parent_company"])
        self.assertNotIn("parent", result["datasets"]["organisations"][0])
        result["datasets"]["people"][0]["languages"].append("EN")
        self.assertNotIn("legacy_payload", history)
        self.assertNotIn("legacy_payload_json", history)
        self.assertEqual(["BM"], snapshot["people"][0]["languages"])
        self.assertEqual(["legacy"], snapshot["person_history"][0]["legacy_payload"]["source"])

    def test_projection_publishes_new_generation_for_history_only_change(self):
        first_view = build_relational_view(self.snapshot())
        changed = self.snapshot(); changed["person_history"][0]["end_year"] = 2025
        second_view = build_relational_view(changed)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = publish_generation(root, baseline_fingerprint=first_view["baseline_fingerprint"], datasets=first_view["datasets"])
            second = publish_generation(root, baseline_fingerprint=second_view["baseline_fingerprint"], datasets=second_view["datasets"])
            self.assertNotEqual(first["generation_id"], second["generation_id"])
            with self.assertRaisesRegex(ValueError, "baseline fingerprint mismatch"):
                read_latest(root, expected_baseline=first_view["baseline_fingerprint"])
            self.assertEqual(second_view["datasets"], read_latest(root, expected_baseline=second_view["baseline_fingerprint"])["datasets"])

    def test_non_json_values_fail_closed(self):
        snapshot = self.snapshot(); snapshot["person_history"][0]["score"] = float("nan")
        with self.assertRaisesRegex(ValueError, "canonical JSON"):
            build_relational_view(snapshot)


class NestedRoleCompatibilityTests(unittest.TestCase):
    """Test nested roles derived from person_history without legacy fallback.
    
    A separate fixture keeps its extra history row out of the base row-count tests."""

    def snapshot(self):
        return {
            "authority": "pocketbase-relational-v2",
            "organisations": [
                {"id": "org00000000001", "org_id": "ORG1", "name": "Alpha", "full_name": "Alpha Berhad"},
                {"id": "org00000000002", "org_id": "ORG2", "name": "Beta"},
            ],
            "people": [
                # The stored roles array here is deliberately wrong: nothing may read it.
                {"id": "per00000000001", "full_name": "Alice", "honorifics": "",
                 "roles": [{"company": "Wrong Name Join"}],
                 "photo_url": "https://photo.test/a.jpg", "risk_notes": "drop"},
            ],
            "person_history": [
                {"id": "his00000000001", "person": "per00000000001", "company": "org00000000001",
                 "role_title": "CEO", "appointment_status": "ended", "verification_status": "verified",
                 "end_year": 2024, "legacy_payload": {"photo_url": "private", "source": ["legacy"]},
                 "legacy_payload_json": "{\"private\":true}", "photo_url": "private",
                 "private_note": "drop"},
                {"id": "his00000000002", "person": "per00000000001", "company": "org00000000002",
                 "role_title": "Director", "appointment_status": "future",
                 "verification_status": "legacy_unverified", "start_year": 2028},
                # Unresolved company on a person who DOES exist, so the unresolved label is
                # observable in the derived output rather than filtered out with its person.
                {"id": "his00000000004", "person": "per00000000001", "company": "",
                 "company_name_raw": "Gamma Holdings", "role_title": "Adviser",
                 "appointment_status": "current", "verification_status": "legacy_unverified",
                 "start_year": 2019, "start_precision": "year"},
            ],
        }

    def derive(self):
        from talent_ingest.relational_view import derive_compatibility_people
        return derive_compatibility_people(self.snapshot())

    def test_roles_are_derived_from_history_not_from_a_stored_roles_array(self):
        people = self.derive()
        roles = people["per00000000001"]["roles"]
        self.assertEqual(3, len(roles))
        self.assertNotIn("Wrong Name Join", [role.get("company") for role in roles],
                         "the stored people.roles array must never be read as authority")
        self.assertEqual({"his00000000001", "his00000000002", "his00000000004"},
                         {role["history_id"] for role in roles})

    def test_company_is_joined_by_record_id_and_unresolved_is_labelled_not_dropped(self):
        roles = {r["history_id"]: r for r in self.derive()["per00000000001"]["roles"]}
        resolved = roles["his00000000001"]
        self.assertEqual(("Alpha", "ORG1", "resolved"),
                         (resolved["organization"], resolved["org_id"], resolved["company_relation_status"]))
        unresolved = roles["his00000000004"]
        self.assertEqual("", unresolved["organization"])
        self.assertEqual("", unresolved["org_id"])
        self.assertEqual("unresolved", unresolved["company_relation_status"])
        self.assertEqual("Gamma Holdings", unresolved["company_name_raw"],
                         "raw name is retained as raw, never promoted to a resolved join")

    def test_archived_legacy_payload_is_never_read_into_the_projection(self):
        roles = {r["history_id"]: r for r in self.derive()["per00000000001"]["roles"]}
        leaked = roles["his00000000001"]
        for field in ("legacy_payload", "legacy_payload_json", "photo_url", "private_note", "source"):
            self.assertNotIn(field, leaked)

    def test_status_labels_and_currentness_come_from_appointment_status(self):
        roles = {r["history_id"]: r for r in self.derive()["per00000000001"]["roles"]}
        self.assertFalse(roles["his00000000001"]["is_current"])
        self.assertEqual("ended", roles["his00000000001"]["status"])
        self.assertFalse(roles["his00000000002"]["is_current"], "a future appointment is not current")
        self.assertTrue(roles["his00000000004"]["is_current"])
        self.assertEqual("verified", roles["his00000000001"]["verification_status"])
        self.assertEqual("legacy_unverified", roles["his00000000004"]["verification_status"],
                         "an unverified fact stays labelled unverified")

    def test_year_aliases_and_precision_are_preserved_without_inventing_parts(self):
        roles = {r["history_id"]: r for r in self.derive()["per00000000001"]["roles"]}
        ended = roles["his00000000001"]
        self.assertEqual(2024, ended["year_to"])
        self.assertEqual(ended["end_year"], ended["year_to"])
        self.assertIsNone(ended["start_year"], "an absent date part stays None, never 0 or invented")
        partial = roles["his00000000004"]
        self.assertEqual(2019, partial["year_from"])
        self.assertEqual("year", partial["start_precision"])
        self.assertIsNone(partial["start_month"])

    def test_a_person_with_no_history_gets_an_empty_role_list_not_a_missing_key(self):
        snapshot = self.snapshot()
        snapshot["people"].append({"id": "per00000000009", "full_name": "Bob"})
        from talent_ingest.relational_view import derive_compatibility_people
        self.assertEqual([], derive_compatibility_people(snapshot)["per00000000009"]["roles"])

    def test_photos_and_opaque_person_fields_are_still_excluded(self):
        person = self.derive()["per00000000001"]
        for field in ("photo_url", "risk_notes"):
            self.assertNotIn(field, person)
        self.assertEqual("", person["name_honorifics"])

    def test_wrong_authority_or_collection_set_fails_closed(self):
        from talent_ingest.relational_view import derive_compatibility_people
        bad = self.snapshot()
        bad["authority"] = "something-else"
        with self.assertRaises(ValueError):
            derive_compatibility_people(bad)
        missing = self.snapshot()
        del missing["people"]
        with self.assertRaises(ValueError):
            derive_compatibility_people(missing)


if __name__ == "__main__":
    unittest.main()
