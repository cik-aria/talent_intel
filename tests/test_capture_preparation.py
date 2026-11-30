"""Read-only capture preparation for a future production transaction."""
from datetime import datetime, timezone, timedelta
import hashlib
from pathlib import Path
import tempfile
import unittest

from talent_ingest.artifacts import save_snapshot
from talent_ingest.source_registry import prepare_capture_registration, fingerprint, CONFIG


class CapturePreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 9, 23, 9, tzinfo=timezone.utc)
        self.company = {"id": "company00000001", "org_id": "ORG001", "name": "Synthetic Company"}
        self.endpoint = {
            "id": "endpoint0000001", "company": self.company["id"],
            "url": "https://example.org/board", "purpose": "board",
            "allowed_facts": ["role_title"], "adapter_version": "synthetic:v1",
            "authority_class": "primary", "replaces": "", "discovery_scope": "",
        }
        self.content = "Synthetic Company board: Jane Tan, Chairperson"

    def snapshot(self, *, org_id="ORG001", content=None, observed=None, failures=None):
        return save_snapshot(
            self.root, company="Synthetic Company", org_id=org_id,
            website="https://example.org",
            pages=[{"url": self.endpoint["url"],
                    "content": self.content if content is None else content,
                    "fetched_at": (observed or self.now).isoformat()}],
            failures=failures or [],
        )

    def test_exact_immutable_metadata_and_original_observation(self):
        manifest = self.snapshot(observed=self.now - timedelta(minutes=2))
        record, content = prepare_capture_registration(
            self.root, self.endpoint, self.company, manifest, now=self.now)
        self.assertEqual(content, self.content)
        self.assertEqual(record["registry"], self.endpoint["id"])
        self.assertEqual(record["content_sha256"], hashlib.sha256(self.content.encode()).hexdigest())
        self.assertEqual(record["capture_key"][:15], record["id"])
        self.assertEqual(record["registry_fingerprint"],
                         fingerprint({key: self.endpoint.get(key, "") for key in CONFIG}))
        self.assertEqual(record["fetched_at"], (self.now - timedelta(minutes=2))
                         .isoformat(timespec="milliseconds"))
        self.assertEqual(record["capture_status"], "fetched")
        self.assertEqual(record["artifact_key"], "blobs/" + record["content_sha256"] + "/document.md")
        self.assertEqual(record["manifest_key"], manifest.relative_to(self.root).as_posix())

    def test_tamper_wrong_company_partial_and_old_capture_fail_closed(self):
        manifest = self.snapshot()
        blob = self.root / "blobs" / hashlib.sha256(self.content.encode()).hexdigest() / "document.md"
        blob.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source hash mismatch"):
            prepare_capture_registration(self.root, self.endpoint, self.company, manifest, now=self.now)
        wrong = self.snapshot(org_id="OTHER", content="Other board")
        with self.assertRaisesRegex(ValueError, "company mismatch"):
            prepare_capture_registration(self.root, self.endpoint, self.company, wrong, now=self.now)
        partial = self.snapshot(content="Partial board", failures=["second page failed"])
        with self.assertRaisesRegex(ValueError, "partial or failed"):
            prepare_capture_registration(self.root, self.endpoint, self.company, partial, now=self.now)
        old = self.snapshot(content="Old board", observed=self.now - timedelta(hours=25))
        with self.assertRaisesRegex(ValueError, "stale source"):
            prepare_capture_registration(self.root, self.endpoint, self.company, old, now=self.now)

    def test_endpoint_company_and_capture_path_must_match(self):
        manifest = self.snapshot()
        with self.assertRaisesRegex(ValueError, "endpoint company mismatch"):
            prepare_capture_registration(
                self.root, {**self.endpoint, "company": "othercompany001"},
                self.company, manifest, now=self.now)
        nested = save_snapshot(
            self.root / "nested", company="Synthetic Company", org_id="ORG001",
            website="https://example.org",
            pages=[{"url": self.endpoint["url"], "content": self.content,
                    "fetched_at": self.now.isoformat()}], failures=[])
        with self.assertRaisesRegex(ValueError, "manifest outside"):
            prepare_capture_registration(self.root, self.endpoint, self.company,
                                         nested, now=self.now)


if __name__ == "__main__":
    unittest.main()
