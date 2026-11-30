import importlib.util
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from talent_ingest.artifacts import atomic_json, save_snapshot
from talent_ingest.pocketbase import checksum, save_snapshot as save_pb_snapshot

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "audit_refresh_readiness", ROOT / "scripts" / "audit_refresh_readiness.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class OfflineRefreshReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 9, 21, 1, tzinfo=timezone.utc)

    def capture(self, observed):
        return save_snapshot(
            self.root / "var" / "ingestion",
            company="Example Berhad",
            org_id="ORG1",
            website="https://example.org",
            pages=[{
                "url": "https://example.org/board",
                "content": "## Board\n\nJane Example",
                "fetched_at": observed.isoformat().replace("+00:00", "Z"),
            }],
            failures=[],
        )

    def inventory(self):
        target = self.root / "docs" / "plans" / "2026-09-20-company-coverage-inventory.md"
        target.parent.mkdir(parents=True)
        target.write_text(
            "## P1 - selected\n\n"
            "| Organisation ID | Name | Type | Website | Note |\n"
            "|---|---|---|---|---|\n"
            "| ORG1 | Example | Insurance | Present | |\n",
            encoding="utf-8",
        )

    def pb_snapshot(self):
        save_pb_snapshot(
            self.root / "var" / "pb_cache",
            "https://pb.example",
            {
                "people": [{"id": "person1", "full_name": "Example Person"}],
                "organisations": [{"id": "company1", "org_id": "ORG1", "name": "Example"}],
                "deletions": [],
            },
        )

    def test_fresh_stale_and_invalid_categories_are_separate(self):
        fresh = self.capture(self.now - timedelta(hours=23))
        self.assertEqual(audit.classify_capture(fresh, now=self.now)["status"], "fresh")
        stale = self.capture(self.now - timedelta(hours=25))
        self.assertEqual(audit.classify_capture(stale, now=self.now)["status"], "stale")
        manifest = self.capture(self.now)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        blob = manifest.parents[2] / "blobs" / data["pages"][0]["sha256"] / "document.md"
        blob.write_text("tampered", encoding="utf-8")
        result = audit.classify_capture(manifest, now=self.now)
        self.assertEqual(result["status"], "checksum_invalid")
        self.assertIn("source hash mismatch", result["reason"])
        malformed = manifest.parent.parent / "not-an-object" / "manifest.json"
        malformed.parent.mkdir()
        malformed.write_text("[]", encoding="utf-8")
        latest, count = audit.latest_fetched_manifests(self.root, {"ORG1"})
        self.assertEqual(count, 1)
        self.assertIn("ORG1", latest)

    def test_selected_scope_uses_unique_canonical_ids_and_safe_paths(self):
        inventory = {
            "ORG1": {"cohort": "P1", "historical_type": "Insurance"},
            "ORG2": {"cohort": "P2", "historical_type": "Statutory Body"},
        }
        organisations = [
            {"id": "pb1", "org_id": "ORG1"},
            {"id": "pb2", "org_id": "ORG2"},
            {"id": "pb3", "org_id": "OTHER"},
        ]
        plan, selected = audit.selected_org_ids(inventory, organisations)
        self.assertEqual(selected, ["ORG1", "ORG2"])
        self.assertEqual(plan["selected"], 2)
        self.assertEqual(plan["retained_outside_scope"], 1)
        with self.assertRaisesRegex(ValueError, "ambiguous PocketBase organisation ID"):
            audit.selected_org_ids(inventory, organisations + [{"id": "pb4", "org_id": "ORG1"}])
        key = audit.safe_detail_key("../../escape")
        self.assertNotIn("/", key)
        self.assertNotIn("\\", key)

    def test_audit_is_current_only_and_writes_under_supplied_root(self):
        self.inventory()
        self.pb_snapshot()
        report = audit.audit(self.root)
        self.assertEqual(report["selected_canonical_ids"], 1)
        self.assertEqual(report["capture_counts"]["missing_capture"], 1)
        self.assertEqual(report["capture_freshness_eligible"], 0)
        self.assertTrue((self.root / "var" / "offline_refresh" / "readiness.json").is_file())
        details = list((self.root / "var" / "offline_refresh" / "companies").glob("*/readiness.json"))
        self.assertEqual(len(details), 1)
        self.assertEqual(json.loads(details[0].read_text())["org_id"], "ORG1")

    def test_missing_pb_collection_is_explicitly_rejected(self):
        self.inventory()
        cache = self.root / "var" / "pb_cache"
        target = cache / "bad" / "snapshot.json"
        payload = {
            "schema_version": 1,
            "kind": "pb_snapshot",
            "authority": "pocketbase",
            "source_url": "https://pb.example",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "collections": {
                "people": [{"id": "person1"}],
                "organisations": [{"id": "company1", "org_id": "ORG1"}],
            },
        }
        payload["sha256"] = checksum(payload)
        atomic_json(target, payload)
        atomic_json(cache / "latest.json", {"snapshot_path": str(target.resolve()), "sha256": payload["sha256"]})
        with self.assertRaisesRegex(ValueError, "missing required collections"):
            audit.audit(self.root)


if __name__ == "__main__":
    unittest.main()
