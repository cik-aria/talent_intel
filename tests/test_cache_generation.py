import json
import tempfile
import unittest
from pathlib import Path

from talent_ingest.cache_generation import publish_generation, read_latest


class CacheGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.baseline = "a" * 64

    def tearDown(self):
        self.tmp.cleanup()

    def test_publishes_and_reads_one_complete_generation(self):
        manifest = publish_generation(self.root, baseline_fingerprint=self.baseline,
                                      datasets={"profiles": [{"id": "p1"}], "counts": {"people": 1}})
        loaded = read_latest(self.root, expected_baseline=self.baseline)
        self.assertEqual({"profiles": [{"id": "p1"}], "counts": {"people": 1}}, loaded["datasets"])
        self.assertEqual(manifest["generation_id"], loaded["manifest"]["generation_id"])
        self.assertEqual({"counts", "profiles"}, set(loaded["manifest"]["files"]))

    def test_build_failure_preserves_prior_generation(self):
        first = publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        with self.assertRaises(ValueError):
            publish_generation(self.root, baseline_fingerprint="b" * 64,
                               datasets={"profiles": {"bad": object()}})
        loaded = read_latest(self.root, expected_baseline=self.baseline)
        self.assertEqual(first["generation_id"], loaded["manifest"]["generation_id"])
        self.assertEqual({"profiles": [1]}, loaded["datasets"])

    def test_rejects_tampered_dataset(self):
        publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        pointer = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        target = self.root / pointer["manifest_path"]
        manifest = json.loads(target.read_text(encoding="utf-8"))
        data_path = target.parent / manifest["files"]["profiles"]["path"]
        data_path.write_text("[2]\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "dataset hash mismatch"):
            read_latest(self.root)

    def test_rejects_mixed_pointer_and_baseline(self):
        first = publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        second = publish_generation(self.root, baseline_fingerprint="b" * 64, datasets={"profiles": [2]})
        pointer_path = self.root / "latest.json"
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        pointer["generation_id"] = first["generation_id"]
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid cache pointer"):
            read_latest(self.root)
        pointer["generation_id"] = second["generation_id"]
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "baseline fingerprint mismatch"):
            read_latest(self.root, expected_baseline=self.baseline)

    def test_rejects_manifest_with_rewritten_pointer_hash(self):
        publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        pointer_path = self.root / "latest.json"
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        manifest_path = self.root / pointer["manifest_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["baseline_fingerprint"] = "b" * 64
        raw = (json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        manifest_path.write_bytes(raw)
        import hashlib
        pointer["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "generation identity mismatch"):
            read_latest(self.root)

    def test_syncs_each_dataset_manifest_and_pointer(self):
        from unittest.mock import patch
        with patch("talent_ingest.cache_generation.os.fsync") as sync:
            publish_generation(self.root, baseline_fingerprint=self.baseline,
                               datasets={"profiles": [1], "counts": {"people": 1}})
        self.assertEqual(4, sync.call_count)

    def test_immutable_file_sync_failure_preserves_prior_pointer(self):
        first = publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        from unittest.mock import patch
        with patch("talent_ingest.cache_generation.os.fsync", side_effect=OSError("disk sync failed")):
            with self.assertRaisesRegex(OSError, "disk sync failed"):
                publish_generation(self.root, baseline_fingerprint="b" * 64, datasets={"profiles": [2]})
        loaded = read_latest(self.root, expected_baseline=self.baseline)
        self.assertEqual(first["generation_id"], loaded["manifest"]["generation_id"])
        self.assertEqual({"profiles": [1]}, loaded["datasets"])

    def test_rejects_nan_and_concurrent_publication(self):
        with self.assertRaisesRegex(ValueError, "canonical JSON"):
            publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"scores": [float("nan")]})
        (self.root / ".publish.lock").write_text("busy", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "already in progress"):
            publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"scores": [1]})

    def test_corrupt_existing_generation_is_not_overwritten_or_published(self):
        first = publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        import hashlib
        value = {"profiles": [2]}
        raw = (json.dumps(value["profiles"], sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        files = {"profiles": {"path": "datasets/profiles.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}}
        identity = {"schema_version": 1, "kind": "report_cache_generation", "baseline_fingerprint": "b" * 64, "files": files}
        gid = hashlib.sha256((json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()).hexdigest()
        corrupt = self.root / "generations" / gid / "datasets" / "profiles.json"
        corrupt.parent.mkdir(parents=True)
        corrupt.write_text("corrupt", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "immutable generation collision"):
            publish_generation(self.root, baseline_fingerprint="b" * 64, datasets=value)
        self.assertEqual(first["generation_id"], read_latest(self.root)["manifest"]["generation_id"])
        self.assertEqual("corrupt", corrupt.read_text(encoding="utf-8"))

    def test_pointer_requires_exact_bound_fields(self):
        publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        pointer_path = self.root / "latest.json"
        original = json.loads(pointer_path.read_text(encoding="utf-8"))
        for field in ("generation_id", "manifest_sha256"):
            pointer = dict(original); pointer.pop(field)
            pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "invalid cache pointer"):
                read_latest(self.root)
        pointer = {**original, "extra": True}
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid cache pointer"):
            read_latest(self.root)

    def test_publish_rejects_generation_symlink_escape_before_write(self):
        import hashlib, os
        raw = b"[1]\n"
        files = {"profiles": {"path": "datasets/profiles.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}}
        identity = {"schema_version": 1, "kind": "report_cache_generation", "baseline_fingerprint": self.baseline, "files": files}
        gid = hashlib.sha256((json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()).hexdigest()
        outside = self.root.parent / (self.root.name + "-outside")
        outside.mkdir()
        generation = self.root / "generations" / gid
        generation.parent.mkdir(parents=True)
        try:
            os.symlink(outside, generation, target_is_directory=True)
        except OSError as exc:
            self.skipTest("directory symlinks unavailable: " + str(exc))
        with self.assertRaisesRegex(ValueError, "generation path escapes cache root"):
            publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        self.assertFalse((outside / "datasets" / "profiles.json").exists())

    def test_rejects_pointer_escape_and_unlisted_file(self):
        publish_generation(self.root, baseline_fingerprint=self.baseline, datasets={"profiles": [1]})
        pointer_path = self.root / "latest.json"
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        original = dict(pointer)
        pointer["manifest_path"] = "../outside/manifest.json"
        pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid cache pointer"):
            read_latest(self.root)
        pointer_path.write_text(json.dumps(original), encoding="utf-8")
        manifest_path = self.root / original["manifest_path"]
        (manifest_path.parent / "datasets" / "extra.json").write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected dataset file"):
            read_latest(self.root)


if __name__ == "__main__":
    unittest.main()
