"""talent_ingest.read_model: versioned PocketBase acquisition -> relational projection ->
atomic local report publication, and incompatible-generation rejection.

Unit tests exercise acquisition/publication contracts against fake clients and snapshots.
Integration tests use the disposable PocketBase 0.22.14 Fixture (see relational_fixture.py)
for real acquisition, history-only invalidation end-to-end, and cache-only retry without
a second PocketBase read ("no rescrape").
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from talent_ingest import cache_generation, read_model
from talent_ingest.relational_view import build_relational_view


class FakeClient:
    """Minimal stand-in for SandboxClient's read surface: .collection(name), .records(name)."""

    def __init__(self, schemas, records):
        self.schemas = schemas
        self.records_source = records
        self.calls = []

    def collection(self, name):
        return self.schemas.get(name)

    def records(self, name):
        self.calls.append(name)
        value = self.records_source[name]
        return value() if callable(value) else value


VALID_SCHEMAS = {
    "organisations": {"schema": [{"name": "org_id"}, {"name": "parent_company"},
                                  {"name": "revision"}, {"name": "is_manually_edited"},
                                  {"name": "name"}]},
    "people": {"schema": [{"name": "revision"}, {"name": "is_manually_edited"},
                          {"name": "full_name"}]},
    "person_history": {"schema": [{"name": "person"}, {"name": "company"},
                                  {"name": "appointment_status"}, {"name": "verification_status"},
                                  {"name": "revision"}, {"name": "is_manually_edited"},
                                  {"name": "role_title"}]},
}

VALID_RECORDS = {
    "organisations": [{"id": "org00000000001", "org_id": "ORG1", "name": "Alpha"}],
    "people": [{"id": "per00000000001", "full_name": "Alice"}],
    "person_history": [{"id": "his00000000001", "person": "per00000000001", "company": "org00000000001",
                        "role_title": "CEO", "appointment_status": "current", "verification_status": "verified"}],
}


class AcquisitionUnitTests(unittest.TestCase):
    def test_acquire_produces_exact_shape_build_relational_view_requires(self):
        acquired = read_model.acquire_snapshot(FakeClient(VALID_SCHEMAS, VALID_RECORDS))
        self.assertEqual(read_model.SCHEMA_ACQUISITION_VERSION, acquired["schema_acquisition_version"])
        snapshot = acquired["snapshot"]
        self.assertEqual({"authority", "organisations", "people", "person_history"}, set(snapshot))
        view = build_relational_view(snapshot)
        self.assertEqual("pocketbase-relational-v2", view["authority"])
        self.assertEqual(1, len(view["datasets"]["history"]))

    def test_missing_collection_fails_closed_before_reading_records(self):
        schemas = dict(VALID_SCHEMAS)
        schemas["person_history"] = None
        client = FakeClient(schemas, VALID_RECORDS)
        with self.assertRaisesRegex(ValueError, "missing or unreadable: person_history"):
            read_model.acquire_snapshot(client)
        self.assertEqual([], client.calls)

    def test_unrecognised_schema_version_fails_closed_before_reading_records(self):
        schemas = dict(VALID_SCHEMAS)
        schemas["organisations"] = {"schema": [{"name": "org_id"}, {"name": "name"}]}
        client = FakeClient(schemas, VALID_RECORDS)
        with self.assertRaisesRegex(ValueError, "unsupported PocketBase schema for organisations.*does not understand"):
            read_model.acquire_snapshot(client)
        self.assertEqual([], client.calls)

    def test_change_during_acquisition_is_rejected(self):
        first_call = {"organisations": True}

        def flaky_organisations():
            if first_call["organisations"]:
                first_call["organisations"] = False
                return VALID_RECORDS["organisations"]
            return [{"id": "org00000000001", "org_id": "ORG1", "name": "Alpha Renamed"}]

        records = dict(VALID_RECORDS)
        records["organisations"] = flaky_organisations
        with self.assertRaisesRegex(ValueError, "changed during acquisition"):
            read_model.acquire_snapshot(FakeClient(VALID_SCHEMAS, records))


class PublishAndReadUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def acquired(self):
        return read_model.acquire_snapshot(FakeClient(VALID_SCHEMAS, VALID_RECORDS))

    def test_publish_view_writes_meta_dataset_and_read_compatible_accepts_it(self):
        published = read_model.publish_view(self.root, self.acquired())
        result = read_model.read_compatible(self.root)
        self.assertEqual(published["manifest"]["generation_id"], result["manifest"]["generation_id"])
        meta = result["datasets"]["meta"]
        self.assertEqual("relational-report-view:v1", meta["projection_version"])
        self.assertEqual(read_model.SCHEMA_ACQUISITION_VERSION, meta["schema_acquisition_version"])

    def test_publish_view_rejects_unsupported_acquisition_version_before_any_write(self):
        acquired = self.acquired()
        acquired["schema_acquisition_version"] = "relational-read-model-acquisition:v0-stale"
        with self.assertRaisesRegex(ValueError, "unsupported acquisition version"):
            read_model.publish_view(self.root, acquired)
        self.assertFalse((self.root / "latest.json").exists())

    def test_publish_view_is_safe_to_retry_from_the_same_acquired_snapshot(self):
        acquired = self.acquired()
        first = read_model.publish_view(self.root, acquired)
        second = read_model.publish_view(self.root, acquired)
        self.assertEqual(first["manifest"]["generation_id"], second["manifest"]["generation_id"])

    def test_read_compatible_rejects_a_generation_from_a_newer_projection_version(self):
        read_model.publish_view(self.root, self.acquired())
        with patch("talent_ingest.read_model.PROJECTION_VERSION", "relational-report-view:v2"):
            with self.assertRaisesRegex(ValueError, "incompatible report generation.*projection_version"):
                read_model.read_compatible(self.root)

    def test_read_compatible_rejects_a_generation_from_an_unsupported_acquisition_version(self):
        read_model.publish_view(self.root, self.acquired())
        with patch("talent_ingest.read_model.SUPPORTED_SCHEMA_ACQUISITION_VERSIONS", {"relational-read-model-acquisition:v9"}):
            with self.assertRaisesRegex(ValueError, "incompatible report generation.*schema_acquisition_version"):
                read_model.read_compatible(self.root)

    def test_read_compatible_rejects_a_generation_published_without_read_model_meta(self):
        view = build_relational_view(self.acquired()["snapshot"])
        cache_generation.publish_generation(self.root, baseline_fingerprint=view["baseline_fingerprint"],
                                            datasets=view["datasets"])
        with self.assertRaisesRegex(ValueError, "no acquisition/projection metadata"):
            read_model.read_compatible(self.root)


class InMemoryRemote:
    """Fake remote object store standing in for a real future remote target: content-
    addressed blob get/put plus a named pointer. A real uploader would implement the same
    four-method protocol against an actual remote (e.g. Cloudflare)."""

    def __init__(self):
        self.blobs = {}
        self.pointer = None
        self.put_calls = []

    def get(self, path):
        return self.blobs.get(path)

    def put(self, path, raw):
        self.put_calls.append(path)
        self.blobs[path] = raw

    def read_pointer(self):
        return self.pointer

    def write_pointer(self, raw):
        self.pointer = raw


class FlakyRemote:
    """Wraps a remote and raises on put() for configured paths, to rehearse a forced
    failure partway through an upload sequence without any real network involved."""

    def __init__(self, inner, fail_on_put_paths=()):
        self.inner = inner
        self.fail_on_put_paths = set(fail_on_put_paths)

    def get(self, path):
        return self.inner.get(path)

    def put(self, path, raw):
        if path in self.fail_on_put_paths:
            raise RuntimeError("simulated remote upload failure: " + path)
        self.inner.put(path, raw)

    def read_pointer(self):
        return self.inner.read_pointer()

    def write_pointer(self, raw):
        self.inner.write_pointer(raw)


class RemoteUploadUnitTests(unittest.TestCase):
    """report cache remote publication contract: cache_generation.publish_generation already proves
        local atomicity; these tests prove upload_generation carries the same validate-then-
        switch discipline one layer further out, against a local fake standing in for a real
        remote target, with no PocketBase or network access of its own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def acquired(self, history_records=None):
        records = dict(VALID_RECORDS)
        if history_records is not None:
            records["person_history"] = history_records
        return read_model.acquire_snapshot(FakeClient(VALID_SCHEMAS, records))

    def test_upload_generation_pushes_all_files_and_switches_remote_pointer(self):
        published = read_model.publish_view(self.root, self.acquired())
        remote = InMemoryRemote()
        result = read_model.upload_generation(
            self.root, published["manifest"]["generation_id"], remote,
            expected_baseline=published["baseline_fingerprint"])
        self.assertEqual(published["manifest"]["generation_id"], result["generation_id"])
        self.assertEqual({"diagnostics", "history", "meta", "organisations", "people"}, set(result["uploaded_files"]))
        latest = read_model.read_remote_latest(remote, expected_baseline=published["baseline_fingerprint"])
        self.assertEqual(published["manifest"]["generation_id"], latest["manifest"]["generation_id"])
        local = cache_generation.read_latest(self.root)
        self.assertEqual(local["datasets"], latest["datasets"])

    def test_upload_generation_is_idempotent_and_skips_already_present_blobs(self):
        published = read_model.publish_view(self.root, self.acquired())
        remote = InMemoryRemote()
        read_model.upload_generation(self.root, published["manifest"]["generation_id"], remote)
        puts_after_first = len(remote.put_calls)
        self.assertGreater(puts_after_first, 0)
        again = read_model.upload_generation(self.root, published["manifest"]["generation_id"], remote)
        self.assertEqual(puts_after_first, len(remote.put_calls))
        latest = read_model.read_remote_latest(remote)
        self.assertEqual(again["pointer"]["generation_id"], latest["manifest"]["generation_id"])

    def test_upload_failure_partway_leaves_previous_remote_generation_intact_then_retry_converges(self):
        # Publish and fully upload generation A.
        first_local = read_model.publish_view(self.root, self.acquired())
        remote = InMemoryRemote()
        read_model.upload_generation(self.root, first_local["manifest"]["generation_id"], remote,
                                     expected_baseline=first_local["baseline_fingerprint"])
        a_pointer_bytes = remote.read_pointer()
        a_blob_count = len(remote.blobs)

        # Publish generation B locally (history-only change) but do NOT touch PocketBase
        # again to get it -- this simulates already having acquired/published locally and
        # now only retrying the upload step.
        changed_history = [dict(VALID_RECORDS["person_history"][0], role_title="Chairman")]
        second_local = read_model.publish_view(self.root, self.acquired(changed_history))
        self.assertNotEqual(first_local["manifest"]["generation_id"], second_local["manifest"]["generation_id"])

        # Force a failure partway through B's upload: let the earlier-sorted "diagnostics"
        # dataset succeed, then fail on "history".
        b_generation = second_local["manifest"]["generation_id"]
        b_history_path = f"generations/{b_generation}/{second_local['manifest']['files']['history']['path']}"
        flaky = FlakyRemote(remote, fail_on_put_paths={b_history_path})
        with self.assertRaisesRegex(RuntimeError, "simulated remote upload failure"):
            read_model.upload_generation(self.root, b_generation, flaky,
                                         expected_baseline=second_local["baseline_fingerprint"])

        # The remote's "latest" must still be exactly generation A: no pointer flip, and
        # A's own blobs are untouched (they live under a different generation_id prefix).
        self.assertEqual(a_pointer_bytes, remote.read_pointer())
        still_a = read_model.read_remote_latest(remote, expected_baseline=first_local["baseline_fingerprint"])
        self.assertEqual(first_local["manifest"]["generation_id"], still_a["manifest"]["generation_id"])
        # Some of B's files partially landed (diagnostics succeeded before history failed);
        # that partial data must not be reachable as "latest" through the pointer.
        self.assertGreater(len(remote.blobs), a_blob_count)

        # Retry using ONLY the local generation id -- no PocketBase client is even in scope
        # here, proving the retry cannot re-acquire/re-scrape.
        retried = read_model.upload_generation(self.root, b_generation, remote,
                                               expected_baseline=second_local["baseline_fingerprint"])
        self.assertEqual(b_generation, retried["generation_id"])
        latest = read_model.read_remote_latest(remote, expected_baseline=second_local["baseline_fingerprint"])
        self.assertEqual(b_generation, latest["manifest"]["generation_id"])

        # A third call (nothing left to do) is idempotent: no new puts, same pointer.
        blobs_before = dict(remote.blobs)
        pointer_before = remote.read_pointer()
        read_model.upload_generation(self.root, b_generation, remote,
                                     expected_baseline=second_local["baseline_fingerprint"])
        self.assertEqual(blobs_before, remote.blobs)
        self.assertEqual(pointer_before, remote.read_pointer())

    def test_upload_generation_rejects_a_remote_that_silently_corrupts_a_write(self):
        published = read_model.publish_view(self.root, self.acquired())

        class CorruptingRemote(InMemoryRemote):
            def put(self, path, raw):
                super().put(path, raw + b"tampered")

        remote = CorruptingRemote()
        with self.assertRaisesRegex(ValueError, "remote upload did not verify"):
            read_model.upload_generation(self.root, published["manifest"]["generation_id"], remote)
        self.assertIsNone(remote.read_pointer())

    def test_upload_generation_rejects_a_local_generation_id_that_does_not_exist(self):
        with self.assertRaisesRegex(ValueError, "local generation not found"):
            read_model.upload_generation(self.root, "a" * 64, InMemoryRemote())

    def test_upload_generation_refuses_a_tampered_local_dataset_before_any_remote_write(self):
        published = read_model.publish_view(self.root, self.acquired())
        generation_dir = self.root / "generations" / published["manifest"]["generation_id"]
        (generation_dir / "datasets" / "organisations.json").write_text("[]\n", encoding="utf-8")
        remote = InMemoryRemote()
        with self.assertRaises(ValueError):
            read_model.upload_generation(self.root, published["manifest"]["generation_id"], remote)
        self.assertIsNone(remote.read_pointer())
        self.assertEqual([], remote.put_calls)

    def test_read_remote_latest_rejects_an_empty_remote(self):
        with self.assertRaisesRegex(ValueError, "no published generation"):
            read_model.read_remote_latest(InMemoryRemote())


class CountingClient:
    """Wraps a real client and counts .records() calls, to prove a retry made no new PB read."""

    def __init__(self, inner):
        self.inner = inner
        self.records_calls = 0

    def collection(self, name):
        return self.inner.collection(name)

    def records(self, name):
        self.records_calls += 1
        return self.inner.records(name)


class RealPocketBaseIntegrationTests(unittest.TestCase):
    def setUp(self):
        from relational_fixture import Fixture
        from talent_ingest.relational_schema import migrate
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.pb = Fixture()
        self.addCleanup(self.pb.close)
        people, orgs = self.pb.seed([{"name": "full_name", "type": "text"}], [{"full_name": "Jane Tan"}])
        migrate(self.pb.client, dry_run=False)
        self.person = people[0]
        self.company = orgs[0]
        self.history = self.pb.client.request("POST", "/api/collections/person_history/records", {
            "person": self.person["id"], "company": self.company["id"], "role_title": "CEO",
            "appointment_status": "current", "verification_status": "verified",
        })

    def test_acquisition_against_real_pocketbase_matches_required_shape(self):
        acquired = read_model.acquire_snapshot(self.pb.client)
        self.assertEqual(read_model.SCHEMA_ACQUISITION_VERSION, acquired["schema_acquisition_version"])
        view = build_relational_view(acquired["snapshot"])
        self.assertEqual(1, len(view["datasets"]["history"]))
        self.assertEqual("CEO", view["datasets"]["history"][0]["role_title"])

    def test_acquisition_against_unmigrated_schema_fails_closed(self):
        from relational_fixture import Fixture
        bare = Fixture()
        self.addCleanup(bare.close)
        bare.seed([{"name": "full_name", "type": "text"}], [{"full_name": "No Migration"}])
        with self.assertRaisesRegex(ValueError, "unsupported PocketBase schema for organisations"):
            read_model.acquire_snapshot(bare.client)

    def test_history_only_change_invalidates_baseline_while_organisations_and_people_stay_identical(self):
        first = read_model.acquire_and_publish(self.root, self.pb.client)
        self.pb.client.request("PATCH", "/api/collections/person_history/records/" + self.history["id"],
                               {"role_title": "Chairman"})
        second = read_model.acquire_and_publish(self.root, self.pb.client)
        self.assertNotEqual(first["baseline_fingerprint"], second["baseline_fingerprint"])
        self.assertNotEqual(first["manifest"]["generation_id"], second["manifest"]["generation_id"])
        self.assertEqual(first["manifest"]["files"]["organisations"]["sha256"],
                         second["manifest"]["files"]["organisations"]["sha256"])
        self.assertEqual(first["manifest"]["files"]["people"]["sha256"],
                         second["manifest"]["files"]["people"]["sha256"])
        self.assertNotEqual(first["manifest"]["files"]["history"]["sha256"],
                            second["manifest"]["files"]["history"]["sha256"])
        latest = read_model.read_compatible(self.root)
        self.assertEqual(second["manifest"]["generation_id"], latest["manifest"]["generation_id"])

    def test_cache_only_retry_after_publish_failure_does_not_rescrape_pocketbase(self):
        baseline = read_model.acquire_and_publish(self.root, self.pb.client)
        baseline_manifest_path = self.root / "generations" / baseline["manifest"]["generation_id"] / "manifest.json"
        baseline_manifest_bytes = baseline_manifest_path.read_bytes()

        self.pb.client.request("PATCH", "/api/collections/person_history/records/" + self.history["id"],
                               {"role_title": "Chairman"})

        counting = CountingClient(self.pb.client)
        acquired = read_model.acquire_snapshot(counting)
        calls_after_acquisition = counting.records_calls
        self.assertGreater(calls_after_acquisition, 0)

        with patch("talent_ingest.cache_generation.os.fsync", side_effect=OSError("disk sync failed")):
            with self.assertRaisesRegex(OSError, "disk sync failed"):
                read_model.publish_view(self.root, acquired)
        self.assertEqual(calls_after_acquisition, counting.records_calls)
        still_latest = cache_generation.read_latest(self.root)
        self.assertEqual(baseline["manifest"]["generation_id"], still_latest["manifest"]["generation_id"])
        self.assertEqual(baseline_manifest_bytes, baseline_manifest_path.read_bytes())

        retried = read_model.publish_view(self.root, acquired)
        self.assertEqual(calls_after_acquisition, counting.records_calls)
        self.assertNotEqual(baseline["manifest"]["generation_id"], retried["manifest"]["generation_id"])

        again = read_model.publish_view(self.root, acquired)
        self.assertEqual(retried["manifest"]["generation_id"], again["manifest"]["generation_id"])
        self.assertEqual(calls_after_acquisition, counting.records_calls)

        self.assertEqual(baseline_manifest_bytes, baseline_manifest_path.read_bytes())
        latest = read_model.read_compatible(self.root)
        self.assertEqual(retried["manifest"]["generation_id"], latest["manifest"]["generation_id"])


if __name__ == "__main__":
    unittest.main()
