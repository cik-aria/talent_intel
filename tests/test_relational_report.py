"""Compare relational report projections and exports with disposable PocketBase data."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from relational_fixture import Fixture
from talent_ingest.pocketbase import load_report
from talent_ingest.read_model import SCHEMA_ACQUISITION_VERSION, acquire_snapshot
from talent_ingest.relational_report import build_report
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import path_for

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def acquired(snapshot):
    return {"schema_acquisition_version": SCHEMA_ACQUISITION_VERSION,
            "observed_collection_fields": {}, "snapshot": snapshot}


def synthetic_snapshot():
    return {
        "authority": "pocketbase-relational-v2",
        "organisations": [{"id": "org00000000001", "org_id": "ORG1", "name": "Alpha Berhad"},
                          {"id": "org00000000002", "org_id": "ORG2", "name": "Beta Group"}],
        "people": [{"id": "per00000000001", "full_name": "Alice Wong", "roles": [{"organization": "Wrong"}]},
                   {"id": "per00000000002", "full_name": "Bob Lim"}],
        "person_history": [
            {"id": "his00000000001", "person": "per00000000001", "company": "org00000000001",
             "role_title": "Group CEO", "appointment_status": "current", "verification_status": "verified",
             "start_year": 2021, "start_precision": "year"},
            {"id": "his00000000002", "person": "per00000000001", "company": "org00000000002",
             "role_title": "Chief Financial Officer", "appointment_status": "ended",
             "verification_status": "verified", "start_year": 2015, "end_year": 2020,
             "start_precision": "year", "end_precision": "year"},
            {"id": "his00000000003", "person": "per00000000002", "company": "",
             "company_name_raw": "Gamma Sdn Bhd", "role_title": "Director", "appointment_status": "current",
             "verification_status": "legacy_unverified"},
        ],
    }


class RelationalReportShapeTests(unittest.TestCase):
    def test_report_is_accepted_by_load_report_and_labelled_relational(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.json"
            report = build_report(acquired(synthetic_snapshot()))
            path.write_text(json.dumps(report), encoding="utf-8")
            loaded = load_report(path)
        self.assertEqual("relational-v2", loaded["_cache"]["report_model"])
        self.assertEqual(2, loaded["stats"]["total"])
        alice = next(p for p in loaded["people"] if p["_pid"] == "per00000000001")
        self.assertEqual({"his00000000001", "his00000000002"}, {r["history_id"] for r in alice["roles"]})
        self.assertNotIn("Wrong", [r["organization"] for r in alice["roles"]])

    def test_unresolved_and_unverified_roles_are_labelled_not_dropped(self):
        bob = next(p for p in build_report(acquired(synthetic_snapshot()))["people"] if p["_pid"] == "per00000000002")
        role = bob["roles"][0]
        self.assertEqual(("", "unresolved", "Gamma Sdn Bhd", "legacy_unverified"),
                         (role["organization"], role["company_relation_status"], role["company_name_raw"],
                          role["verification_status"]))

    def test_relationships_succession_and_pathways_consume_it_unchanged(self):
        import build_pathways
        import build_relationships
        import build_succession
        report = build_report(acquired(synthetic_snapshot()))
        people = {p["_pid"]: p for p in report["people"]}
        index = build_relationships.build_org_index(people)
        self.assertIn(build_relationships.normalise_org("Alpha Berhad"), index)
        entry = index[build_relationships.normalise_org("Alpha Berhad")][0]
        self.assertEqual(("per00000000001", 2021, True), (entry["pid"], entry["year_from"], entry["is_current"]))
        mined = build_pathways.mine_target(report["people"], "ceo")
        self.assertEqual(1, mined["n_people"])
        self.assertEqual(build_pathways.normalise_org("Beta Group"), mined["feeder_orgs"][0]["org"])
        self.assertEqual(6, mined["median_years_to_target"])
        self.assertEqual({build_succession.normalise_org("Alpha Berhad"), build_succession.normalise_org("Beta Group")},
                         build_succession.candidate_orgs(people["per00000000001"]))

    def test_csv_export_uses_persistent_history_ids(self):
        import build_csvs
        report = build_report(acquired(synthetic_snapshot()))
        records = [(Path(p["_pid"]), p) for p in report["people"]]
        rows = build_csvs.assign_role_ids(records, build_csvs.assign_person_ids(records))
        self.assertEqual({"his00000000001", "his00000000002", "his00000000003"}, {r["_role_id"] for r in rows})
        serialized = build_csvs.serialize_role_row(next(r for r in rows if r["_role_id"] == "his00000000002"), "now")
        self.assertEqual(("his00000000002", "ORG2", 2015, 2020, "year", "FALSE"),
                         (serialized["role_id"], serialized["org_id"], serialized["year_from"],
                          serialized["year_to"], serialized["year_from_precision"], serialized["is_current"]))
        legacy = build_csvs.assign_role_ids([(Path("x"), {"id": "x", "full_name": "L", "roles": [{"role_title": "Old"}]})], {"x": "x"})
        self.assertEqual("ROL00001", legacy[0]["_role_id"], "a legacy role without history_id keeps the sequential fallback")

    def test_wrong_acquisition_version_or_authority_fails_closed(self):
        bad = acquired(synthetic_snapshot())
        bad["schema_acquisition_version"] = "future:v9"
        with self.assertRaises(ValueError):
            build_report(bad)
        wrong = acquired({**synthetic_snapshot(), "authority": "legacy"})
        with self.assertRaises(ValueError):
            build_report(wrong)


class RelationalReportPocketBaseTests(unittest.TestCase):
    """report cache representative comparison and history-only invalidation on a real disposable PB."""

    def setUp(self):
        self.pb = Fixture()
        self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed([{"name": "full_name", "type": "text"},
                                     {"name": "roles", "type": "json", "options": {"maxSize": 1000000}}],
                                    [{"full_name": "Alice Wong", "roles": []}, {"full_name": "Bob Lim", "roles": []}])
        migrate(self.pb.client, dry_run=False)
        self.alice, self.bob = people
        self.company = orgs[0]
        self.histories = [
            self.pb.client.request("POST", path_for("person_history"), {
                "person": self.alice["id"], "company": self.company["id"], "role_title": "Group CEO",
                "appointment_status": "current", "verification_status": "verified", "start_year": 2021,
                "start_precision": "year"}),
            self.pb.client.request("POST", path_for("person_history"), {
                "person": self.alice["id"], "company": "", "company_name_raw": "Gamma", "role_title": "Adviser",
                "appointment_status": "ended", "verification_status": "legacy_unverified"}),
        ]

    def test_counts_match_pocketbase_and_history_only_change_invalidates(self):
        first = build_report(acquire_snapshot(self.pb.client))
        pb_people = self.pb.client.records("people")
        pb_histories = self.pb.client.records("person_history")
        self.assertEqual(len(pb_people), first["stats"]["total"])
        alice = next(p for p in first["people"] if p["_pid"] == self.alice["id"])
        self.assertEqual(len([h for h in pb_histories if h["person"] == self.alice["id"]]), len(alice["roles"]))
        self.assertEqual({h["id"] for h in pb_histories if h["person"] == self.alice["id"]},
                         {r["history_id"] for r in alice["roles"]})
        bob = next(p for p in first["people"] if p["_pid"] == self.bob["id"])
        self.assertEqual([], bob["roles"])
        # History-only change: nothing in people/organisations moves.
        self.pb.client.request("PATCH", path_for("person_history", self.histories[0]["id"]), {"role_title": "Chairman"})
        second = build_report(acquire_snapshot(self.pb.client))
        self.assertNotEqual(first["_cache"]["baseline_fingerprint"], second["_cache"]["baseline_fingerprint"])
        self.assertNotEqual(first["_cache"]["people_sha256"], second["_cache"]["people_sha256"])
        self.assertEqual(first["stats"]["total"], second["stats"]["total"])
        self.assertEqual(self.pb.client.records("people"), pb_people, "no canonical people record changed")

    def test_build_data_cli_relational_path_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "data.json"
            env = {**os.environ, "TALENT_PB_TOKEN": self.pb.token}
            result = subprocess.run([sys.executable, str(ROOT / "build_data.py"), "--relational",
                                     "--pb-url", self.pb.url, "--output", str(out)],
                                    capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=120)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("relational-v2", result.stdout)
            loaded = load_report(out)
        self.assertEqual("relational-v2", loaded["_cache"]["report_model"])
        self.assertEqual(2, loaded["stats"]["total"])
        for bad in (["--relational"], ["--relational", "--pb-url", self.pb.url, "--snapshot", "x.json"]):
            result = subprocess.run([sys.executable, str(ROOT / "build_data.py"), *bad, "--output", str(Path(tmp) / "n.json")],
                                    capture_output=True, text=True, cwd=str(ROOT),
                                    env={**os.environ, "TALENT_PB_TOKEN": self.pb.token}, timeout=60)
            self.assertNotEqual(0, result.returncode, bad)


if __name__ == "__main__":
    unittest.main()
