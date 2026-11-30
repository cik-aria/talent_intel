import json
import tempfile
import unittest
from datetime import datetime, timezone

from talent_ingest.pocketbase import checksum
from pathlib import Path

from scripts.audit_cached_data_quality import audit_snapshot, write_report


def snapshot():
    return {
        "schema_version": 1,
        "kind": "pb_snapshot",
        "authority": "pocketbase",
        "source_url": "https://pb.example",
        "fetched_at": "2026-09-20T18:33:49Z",
        "sha256": "a" * 64,
        "collections": {
            "people": [
                {
                    "id": "p1", "full_name": " Alice  Tan ", "slug": "alice-tan",
                    "source_linkedin": "https://linkedin.com/in/alice",
                    "photo_qid": "Q11", "updated": "2026-09-01T00:00:00Z",
                    "roles": [{
                        "role_title": "Director", "organization": "Alpha",
                        "status": "active", "is_current": True,
                        "source": "https://alpha.example/leadership",
                        "source_confidence": 0.8, "year_from": 2024,
                        "year_from_precision": "year", "year_to": "",
                        "year_to_precision": "unknown",
                    }],
                },
                {
                    "id": "p2", "full_name": "alice tan", "slug": "alice-tan-2",
                    "source_linkedin": "https://linkedin.com/in/alice",
                    "photo_qid": "Q11", "updated": "not-a-date",
                    "roles": [{
                        "role_title": "", "organization": "Beta",
                        "status": "", "is_current": "yes", "source": "profile",
                        "source_confidence": 2, "year_from": "",
                        "year_from_precision": "year",
                    }],
                },
                {"id": "p3", "full_name": "Bob", "slug": "bob", "roles": []},
            ],
            "organisations": [
                {
                    "id": "o1", "org_id": "ORG-1", "name": "Acme Berhad",
                    "full_name": "Acme Berhad", "website": "https://acme.example/a",
                    "leadership_url": "", "updated": "2026-08-01T00:00:00Z",
                },
                {
                    "id": "o2", "org_id": "ORG-1", "name": " acme berhad ",
                    "full_name": "ACME BERHAD", "website": "http://acme.example/b",
                    "leadership_url": "javascript:alert(1)", "updated": "",
                },
                {
                    "id": "o3", "org_id": "ORG-3", "name": "Other",
                    "full_name": "Other", "website": "", "leadership_url": "https://other.example",
                    "updated": "bad",
                },
            ],
            "deletions": [],
        },
    }


class AuditCachedDataQualityTests(unittest.TestCase):
    def test_classifies_duplicates_urls_roles_and_unavailable_relations(self):
        # Pinned: current_within_24h is asserted below, so it must not depend on the wall clock.
        report = audit_snapshot(snapshot(), audited_at=datetime(2026, 9, 21, tzinfo=timezone.utc))

        self.assertEqual(report["snapshot"]["counts"], {
            "people": 3, "organisations": 3, "deletions": 0
        })
        self.assertEqual(report["summary"]["external_org_id_collision_candidate_groups"], 1)
        self.assertEqual(
            report["summary"]["external_person_id_collision_candidate_groups"],
            {"source_linkedin": 1, "photo_qid": 1},
        )
        self.assertEqual(report["summary"]["person_name_candidate_groups"], 1)
        self.assertEqual(report["summary"]["organisation_name_candidate_groups"], 1)
        self.assertEqual(report["summary"]["organisation_domain_candidate_groups"], 1)
        self.assertEqual(report["classification"]["identity_candidates"], "candidate_only")
        self.assertNotIn("confirmed_duplicates", report)
        self.assertTrue(report["audit"]["current_within_24h"])
        historical = audit_snapshot(
            snapshot(), max_age_hours=1000,
            audited_at=datetime(2026, 10, 11, tzinfo=timezone.utc),
        )
        self.assertTrue(historical["audit"]["within_accepted_age"])
        self.assertFalse(historical["audit"]["current_within_24h"])
        self.assertEqual(historical["audit"]["basis_mode"], "historical")

        self.assertEqual(report["summary"]["organisation_urls"], {
            "website": {"empty": 1, "malformed": 0, "compound_urls": 0},
            "leadership_url": {"empty": 1, "malformed": 1, "compound_urls": 0},
        })
        self.assertEqual(report["summary"]["roles"]["total"], 2)
        self.assertEqual(report["summary"]["roles"]["people_without_roles"], 1)
        self.assertEqual(report["summary"]["roles"]["malformed_container"], 0)
        self.assertEqual(report["summary"]["roles"]["missing_fields"]["role_title"], 1)
        self.assertEqual(report["summary"]["roles"]["missing_fields"]["status"], 1)
        self.assertEqual(report["summary"]["roles"]["invalid_is_current"], 1)
        self.assertEqual(report["summary"]["roles"]["source_evidence"]["non_url_text"], 1)
        self.assertEqual(report["summary"]["roles"]["source_confidence"]["out_of_range"], 1)
        self.assertEqual(report["summary"]["roles"]["date_precision_conflicts"], 1)

        self.assertEqual(report["availability"]["registration_conflicts"]["status"], "not_available")
        self.assertEqual(report["availability"]["relational_sources"]["status"], "not_available")
        self.assertEqual(report["availability"]["record_evidence"]["status"], "not_available")
        self.assertIsNone(report["summary"]["registration_value_groups"])
        self.assertEqual(report["availability"]["person_history"]["status"], "legacy_embedded_observations")

        duplicate = report["details"]["duplicate_external_org_ids"][0]
        self.assertEqual(duplicate["raw_value"], "ORG-1")
        self.assertEqual(duplicate["record_ids"], ["o1", "o2"])
        candidate = report["details"]["person_name_candidates"][0]
        self.assertEqual(candidate["raw_values"], [" Alice  Tan ", "alice tan"])
        malformed = report["details"]["organisation_url_issues"]["leadership_url"]["malformed"][0]
        self.assertEqual(malformed["record_id"], "o2")
        self.assertEqual(malformed["raw_value"], "javascript:alert(1)")

    def test_leadership_url_classifies_valid_compound_and_malformed_values(self):
        data = snapshot()
        values = [
            ("plain", "https://one.example/leadership"),
            ("compound", "https://one.example/a | https://two.example/b"),
            ("mixed", "https://one.example/a | not-a-url"),
            ("empty_segment", "https://one.example/a | "),
            ("bad_protocol", "ftp://one.example/a | https://two.example/b"),
            ("encoded_pipe", "https://one.example/a%7Cb"),
        ]
        data["collections"]["organisations"] = [
            {
                "id": record_id,
                "org_id": "ORG-" + str(index),
                "name": record_id,
                "website": "",
                "leadership_url": value,
            }
            for index, (record_id, value) in enumerate(values, 1)
        ]

        report = audit_snapshot(data)
        summary = report["summary"]["organisation_urls"]["leadership_url"]
        self.assertEqual(summary, {"empty": 0, "malformed": 3, "compound_urls": 1})
        issues = report["details"]["organisation_url_issues"]["leadership_url"]
        self.assertEqual([row["record_id"] for row in issues["compound_urls"]], ["compound"])
        self.assertEqual(
            issues["compound_urls"][0],
            {
                "record_id": "compound",
                "raw_value": "https://one.example/a | https://two.example/b",
                "parts": ["https://one.example/a", "https://two.example/b"],
            },
        )
        self.assertEqual(
            {row["record_id"] for row in issues["malformed"]},
            {"mixed", "empty_segment", "bad_protocol"},
        )
        flagged = {row["record_id"] for rows in issues.values() for row in rows}
        self.assertNotIn("plain", flagged)
        self.assertNotIn("encoded_pipe", flagged)

    def test_reports_freshness_without_claiming_remote_health(self):
        report = audit_snapshot(snapshot())
        freshness = report["freshness"]
        self.assertEqual(freshness["people"]["updated"]["present"], 2)
        self.assertEqual(freshness["people"]["updated"]["malformed"], 1)
        self.assertEqual(freshness["organisations"]["updated"]["missing"], 1)
        self.assertEqual(freshness["organisations"]["updated"]["malformed"], 1)
        self.assertNotIn("broken", json.dumps(report).lower())

    def test_external_ids_are_exact_and_naive_timestamps_are_malformed(self):
        data = snapshot()
        data["collections"]["organisations"][1]["org_id"] = "org-1"
        data["collections"]["people"][1]["source_linkedin"] = " https://linkedin.com/in/alice "
        data["collections"]["people"][0]["updated"] = "2026-09-01T00:00:00"
        report = audit_snapshot(data, audited_at=datetime(2026, 9, 21, tzinfo=timezone.utc))
        self.assertEqual(report["summary"]["external_org_id_collision_candidate_groups"], 0)
        self.assertEqual(report["summary"]["external_person_id_collision_candidate_groups"]["source_linkedin"], 0)
        self.assertEqual(report["freshness"]["people"]["updated"]["malformed"], 2)

    def test_missing_legacy_collection_fails_closed(self):
        data = snapshot()
        del data["collections"]["organisations"]
        with self.assertRaisesRegex(ValueError, "collections incomplete"):
            audit_snapshot(data)

    def test_main_loads_checksum_verified_snapshot_without_network(self):
        from scripts.audit_cached_data_quality import main
        data = snapshot()
        data["fetched_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        data["sha256"] = checksum({k: v for k, v in data.items() if k != "sha256"})
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "snapshot.json"
            output = Path(tmp) / "out"
            source.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(main(["--snapshot", str(source), "--output", str(output)]), 0)
            self.assertTrue((output / data["sha256"][:16] / "audit.json").is_file())

    def test_writes_private_json_and_markdown_under_snapshot_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path, markdown_path = write_report(snapshot(), Path(tmp))
            self.assertEqual(json_path.parent.name, "a" * 16)
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["snapshot"]["sha256"], "a" * 64)
            text = markdown_path.read_text(encoding="utf-8")
            self.assertIn("ORG-1", text)
            self.assertIn("javascript:alert(1)", text)


if __name__ == "__main__":
    unittest.main()
