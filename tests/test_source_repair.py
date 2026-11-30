import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from talent_ingest.artifacts import save_snapshot
from talent_ingest.source_registry import SourceRegistry
from talent_ingest.source_repair import (
    PermanentSourceError,
    RepairConflict,
    RepairLockedError,
    TemporarySourceError,
    repair_source,
)
from tests.relational_fixture import Fixture
from tests.test_source_registry import MemoryClient


NOW = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
OLD_URL = "https://example.org/board"
NEW_URL = "https://example.org/leadership"
CONTENT = "Example Company\nBoard members\nJane Tan — Chairperson\n"


class RepairHarness:
    def __init__(self, root, client=None):
        self.root = Path(root)
        self.client = client or MemoryClient()
        if not hasattr(self.client, "records"):
            self.client.records = lambda name: list(
                self.client.tables.get(name, {}).values()
            )
        self.registry = SourceRegistry(self.client, self.root)
        self.old = self.registry.register_endpoint(
            company="org000000000001",
            url=OLD_URL,
            purpose="board",
            allowed_facts=["role_title"],
            adapter_version="example-board:v1",
            authority_class="primary",
            discovery_scope="leadership",
        )
        self.registry.set_usability(self.old["id"], "needs_repair", "HTTP 404")
        self.calls = []
        self.discovery_calls = 0

    def manifest(self, url, content=CONTENT):
        return save_snapshot(
            self.root,
            company="Example Company",
            org_id="ORG1",
            website="https://example.org",
            pages=[{
                "url": url,
                "content": content,
                "fetched_at": NOW.isoformat(),
                "format": "markdown",
            }],
            failures=[],
        )

    def certify(self, endpoint, candidate):
        if not candidate["page"]["content"].startswith(
            "Example Company\nBoard members\n"
        ):
            return False
        return {
            "company": endpoint["company"],
            "purpose": endpoint["purpose"],
            "discovery_scope": endpoint["discovery_scope"],
            "url": candidate["url"],
            "adapter_version": endpoint["adapter_version"],
        }

    def run(self, acquire, discover, certify=None, **options):
        return repair_source(
            self.registry,
            self.old["id"],
            self.root / "repair.json",
            now=NOW,
            acquire=acquire,
            discover=discover,
            certify=certify or self.certify,
            **options,
        )


class SourceRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.h = RepairHarness(self.tmp.name)

    def test_temporary_failure_retries_exact_url_then_recovers_original(self):
        attempts = 0

        def acquire(context):
            nonlocal attempts
            attempts += 1
            self.assertEqual(context["url"], OLD_URL)
            if attempts == 1:
                raise TemporarySourceError("timeout")
            return self.h.manifest(OLD_URL)

        result = self.h.run(
            acquire,
            lambda context: self.fail("discovery must not run"),
            max_attempts_per_url=2,
        )
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(attempts, 2)
        self.assertEqual(
            self.h.client.tables["source_registry"][self.h.old["id"]]["usability"],
            "usable",
        )
        self.assertEqual(len(self.h.client.tables["sources"]), 1)

    def test_certified_replacement_preserves_old_endpoint_capture_and_lineage(self):
        prior_manifest = self.h.manifest(OLD_URL)
        prior = self.h.registry.import_capture(self.h.old["id"], prior_manifest, now=NOW)

        def acquire(context):
            if context["url"] == OLD_URL:
                raise PermanentSourceError("404")
            return self.h.manifest(NEW_URL)

        result = self.h.run(acquire, lambda context: [NEW_URL])
        self.assertEqual(result["status"], "replaced")
        replacement = self.h.registry.get("source_registry", result["replacement_endpoint"])
        self.assertEqual(replacement["replaces"], self.h.old["id"])
        self.assertEqual(replacement["company"], self.h.old["company"])
        self.assertEqual(replacement["purpose"], self.h.old["purpose"])
        self.assertEqual(replacement["discovery_scope"], self.h.old["discovery_scope"])
        self.assertEqual(replacement["adapter_version"], self.h.old["adapter_version"])
        self.assertEqual(replacement["usability"], "usable")
        self.assertEqual(
            self.h.registry.get("source_registry", self.h.old["id"])["usability"],
            "needs_repair",
        )
        self.assertIn(prior["id"], self.h.client.tables["sources"])
        self.assertIn(result["source"], self.h.client.tables["sources"])

        def forbidden(*args, **kwargs):
            self.fail("completed repair must not call injected I/O again")

        self.assertEqual(
            self.h.run(forbidden, forbidden),
            result,
        )

    def test_wrong_subject_or_subsidiary_binding_is_rejected(self):
        def acquire(context):
            if context["url"] == OLD_URL:
                raise PermanentSourceError("404")
            return self.h.manifest(NEW_URL, "Subsidiary Company\nBoard members\n")

        def wrong_subject(endpoint, candidate):
            return {
                "company": "subsidiary00001",
                "purpose": endpoint["purpose"],
                "discovery_scope": endpoint["discovery_scope"],
                "url": candidate["url"],
                "adapter_version": endpoint["adapter_version"],
            }

        result = self.h.run(acquire, lambda context: [NEW_URL], certify=wrong_subject)
        self.assertEqual(result["status"], "exhausted")
        self.assertEqual(result["reason"], "no_certified_source")
        self.assertEqual(len(self.h.client.tables["source_registry"]), 1)
        self.assertFalse(self.h.client.tables.get("sources"))

    def test_every_certified_binding_field_must_match_exactly(self):
        for field, wrong in [
            ("company", "subsidiary00001"),
            ("purpose", "management"),
            ("discovery_scope", "subsidiary"),
            ("url", "https://example.org/other"),
            ("adapter_version", "uncertified:v1"),
        ]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                harness = RepairHarness(tmp)

                def acquire(context):
                    if context["url"] == OLD_URL:
                        raise PermanentSourceError("404")
                    return harness.manifest(NEW_URL)

                def mismatch(endpoint, candidate):
                    binding = harness.certify(endpoint, candidate)
                    binding[field] = wrong
                    return binding

                result = harness.run(
                    acquire, lambda context: [NEW_URL], certify=mismatch
                )
                self.assertEqual(result["status"], "exhausted")
                self.assertEqual(len(harness.client.tables["source_registry"]), 1)

    def test_retry_exhaustion_is_durable_and_never_removes_prior_data(self):
        prior = self.h.registry.import_capture(
            self.h.old["id"], self.h.manifest(OLD_URL), now=NOW
        )
        calls = 0

        def acquire(context):
            nonlocal calls
            calls += 1
            raise TemporarySourceError("timeout")

        result = self.h.run(
            acquire,
            lambda context: [NEW_URL],
            max_attempts_per_url=2,
        )
        self.assertEqual(result["status"], "exhausted")
        self.assertEqual(calls, 4)
        self.assertIn(prior["id"], self.h.client.tables["sources"])
        self.assertIn(self.h.old["id"], self.h.client.tables["source_registry"])

        again = self.h.run(
            lambda context: self.fail("exhausted repair cannot retry"),
            lambda context: self.fail("exhausted repair cannot rediscover"),
            max_attempts_per_url=2,
        )
        self.assertEqual(again, result)

    def test_discovery_and_configuration_limits_fail_closed(self):
        def acquire(context):
            raise PermanentSourceError("404")

        result = self.h.run(
            acquire,
            lambda context: [
                "https://example.org/c",
                "https://example.org/a",
                "https://example.org/b",
            ],
            max_candidates=2,
        )
        self.assertEqual(result["reason"], "discovery_candidate_limit_exceeded")
        with self.assertRaises(RepairConflict):
            self.h.run(
                acquire,
                lambda context: [],
                max_candidates=3,
            )

    def test_later_repair_cycle_is_allowed_after_original_url_recovered_then_fails_again(self):
        first = self.h.run(
            lambda context: self.h.manifest(OLD_URL),
            lambda context: self.fail("discovery must not run"),
        )
        self.assertEqual(first["status"], "recovered")
        self.h.registry.set_usability(self.h.old["id"], "needs_repair", "later failure")
        second = repair_source(
            self.h.registry,
            self.h.old["id"],
            Path(self.tmp.name) / "later-cycle.json",
            now=NOW,
            acquire=lambda context: self.h.manifest(OLD_URL),
            discover=lambda context: self.fail("discovery must not run"),
            certify=self.h.certify,
        )
        self.assertEqual(second["status"], "recovered")
        self.assertNotEqual(first["source"], second["source"])

    def test_same_endpoint_cannot_use_second_checkpoint_or_create_second_replacement(self):
        def acquire(context):
            if context["url"] == OLD_URL:
                raise PermanentSourceError("404")
            return self.h.manifest(NEW_URL)

        first = self.h.run(acquire, lambda context: [NEW_URL])
        self.assertEqual(first["status"], "replaced")
        with self.assertRaises(RepairConflict):
            repair_source(
                self.h.registry,
                self.h.old["id"],
                Path(self.tmp.name) / "different.json",
                now=NOW,
                acquire=lambda context: self.fail("second acquisition must not run"),
                discover=lambda context: self.fail("second discovery must not run"),
                certify=self.h.certify,
            )
        replacements = [
            row for row in self.h.client.tables["source_registry"].values()
            if row.get("replaces") == self.h.old["id"]
        ]
        self.assertEqual(len(replacements), 1)

    def test_existing_lock_fails_closed_without_callbacks(self):
        lock = (
            Path(self.tmp.name)
            / ".source-repair"
            / (self.h.old["id"] + ".lock")
        )
        lock.parent.mkdir(parents=True)
        lock.write_text("operator must inspect", encoding="utf-8")
        with self.assertRaises(RepairLockedError):
            self.h.run(
                lambda context: self.fail("acquire must not run"),
                lambda context: self.fail("discover must not run"),
            )
        self.assertTrue(lock.exists())

    def test_invalid_manifest_and_scope_mismatch_do_not_register_replacement(self):
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text("{}", encoding="utf-8")

        def acquire(context):
            if context["url"] == OLD_URL:
                raise PermanentSourceError("404")
            return outside

        result = self.h.run(acquire, lambda context: [NEW_URL])
        self.assertEqual(result["status"], "exhausted")
        self.assertEqual(len(self.h.client.tables["source_registry"]), 1)


class SourceRepairPocketBaseTests(unittest.TestCase):
    def test_disposable_pocketbase_persists_certified_replacement(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        client = fixture.client
        for name, fields in [
            ("talent_migration_sandbox", [{"name": "purpose", "type": "text"}]),
            ("organisations", [
                {"name": "org_id", "type": "text"},
                {"name": "name", "type": "text"},
            ]),
            ("source_registry", [
                {"name": field, "type": "text"}
                for field in (
                    "company", "url", "purpose", "adapter_version",
                    "authority_class", "replaces", "discovery_scope",
                    "registry_key", "usability", "reason",
                )
            ] + [{
                "name": "allowed_facts",
                "type": "json",
                "options": {"maxSize": 100000},
            }]),
            ("sources", [
                {"name": field, "type": "text"}
                for field in (
                    "capture_key", "registry", "source_kind", "url_raw",
                    "url_canonical", "content_sha256", "artifact_key",
                    "manifest_key", "registry_fingerprint", "fetched_at",
                    "capture_status", "media_type",
                )
            ]),
        ]:
            client.request("POST", "/api/collections", {
                "name": name,
                "type": "base",
                "schema": fields,
                "listRule": None,
                "viewRule": None,
                "createRule": None,
                "updateRule": None,
                "deleteRule": None,
            })
        client.request(
            "POST",
            "/api/collections/talent_migration_sandbox/records",
            {"purpose": "relational-shadow-only"},
        )
        company = client.request(
            "POST",
            "/api/collections/organisations/records",
            {"org_id": "ORG1", "name": "Example Company"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry = SourceRegistry(client, root)
            old = registry.register_endpoint(
                company=company["id"],
                url=OLD_URL,
                purpose="board",
                allowed_facts=["role_title"],
                adapter_version="example-board:v1",
                discovery_scope="leadership",
            )
            registry.set_usability(old["id"], "needs_repair", "404")

            def acquire(context):
                if context["url"] == OLD_URL:
                    raise PermanentSourceError("404")
                return save_snapshot(
                    root,
                    company="Example Company",
                    org_id="ORG1",
                    website="https://example.org",
                    pages=[{
                        "url": NEW_URL,
                        "content": CONTENT,
                        "fetched_at": NOW.isoformat(),
                    }],
                    failures=[],
                )

            def certify(endpoint, candidate):
                return {
                    "company": endpoint["company"],
                    "purpose": endpoint["purpose"],
                    "discovery_scope": endpoint["discovery_scope"],
                    "url": candidate["url"],
                    "adapter_version": endpoint["adapter_version"],
                }

            result = repair_source(
                registry,
                old["id"],
                root / "repair.json",
                now=NOW,
                acquire=acquire,
                discover=lambda context: [NEW_URL],
                certify=certify,
            )
            replacement = registry.get(
                "source_registry", result["replacement_endpoint"]
            )
            self.assertEqual(result["status"], "replaced")
            self.assertEqual(replacement["replaces"], old["id"])
            self.assertEqual(replacement["usability"], "usable")
            self.assertEqual(
                registry.get("source_registry", old["id"])["usability"],
                "needs_repair",
            )
            self.assertEqual(len(client.records("sources")), 1)


if __name__ == "__main__":
    unittest.main()
