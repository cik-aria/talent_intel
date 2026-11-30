"""Test PDF cache integrity and source capture persistence.

Cached bytes must match the SHA-256 sidecar. Legacy unverified cache entries
are downloaded again. Provider calls are mocked."""
import contextlib
import hashlib
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class FetchPdfCacheIntegrity(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('engine_prototype')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir_patcher = patch.object(self.module, 'CACHE_DIR', Path(self.tmp.name))
        self.cache_dir_patcher.start()
        self.addCleanup(self.cache_dir_patcher.stop)

    def _fake_download(self, content=b"x" * 20000):
        resp = Mock()
        resp.content = content
        resp.raise_for_status = Mock()
        return resp

    def test_a_fresh_download_writes_a_hash_sidecar_and_can_then_be_reused(self):
        with patch.object(self.module.requests, 'get', return_value=self._fake_download()) as get_mock:
            first = self.module.fetch_pdf("https://example.org/report.pdf")
        with patch.object(self.module.requests, 'get') as get_mock2:
            second = self.module.fetch_pdf("https://example.org/report.pdf")
        get_mock2.assert_not_called()
        self.assertEqual(first, second)

    def test_a_corrupted_cached_file_is_redownloaded_not_silently_trusted(self):
        with patch.object(self.module.requests, 'get', return_value=self._fake_download(b"original" * 2000)):
            path = self.module.fetch_pdf("https://example.org/report.pdf")
        path.write_bytes(b"corrupted" * 2000)  # tamper with the cached file after the fact
        with patch.object(self.module.requests, 'get',
                          return_value=self._fake_download(b"refetched" * 2000)) as get_mock:
            self.module.fetch_pdf("https://example.org/report.pdf")
        get_mock.assert_called_once()
        self.assertEqual(path.read_bytes(), b"refetched" * 2000)

    def test_a_legacy_cache_entry_with_no_sidecar_is_redownloaded_once_then_verified_after(self):
        """A cache file written without integrity metadata has no .sha256 sidecar - it must be
                treated as a miss (not blindly trusted forever), and gets one written going forward."""
        key = hashlib.sha1(b"https://example.org/report.pdf").hexdigest()[:16]
        legacy_path = Path(self.tmp.name) / f"{key}.pdf"
        legacy_path.write_bytes(b"legacy cached content, no sidecar" * 500)
        with patch.object(self.module.requests, 'get',
                          return_value=self._fake_download(b"fresh" * 3000)) as get_mock:
            self.module.fetch_pdf("https://example.org/report.pdf")
        get_mock.assert_called_once()
        sidecar = Path(self.tmp.name) / f"{key}.sha256"
        self.assertTrue(sidecar.exists())
        with patch.object(self.module.requests, 'get') as get_mock2:
            self.module.fetch_pdf("https://example.org/report.pdf")
        get_mock2.assert_not_called()


class RunPipelineSnapshotPersistence(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('engine_prototype')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snapshot_dir = Path(self.tmp.name)

    def _patches(self, pages=("Board profile page one", "Board profile page two"),
                usable_section=True, extract_result=None):
        """Default: a candidate that passes the profiles-section check but extracts 0 directors -
        the pipeline keeps running (tries the next candidate / gives up), letting most of these
        tests observe persistence without needing a real paid extraction call or a real PDF."""
        if extract_result is None:
            extract_result = ({"directors": []}, {})
        return [
            patch.object(self.module, 'fetch_pdf', return_value=Path('fake.pdf')),
            patch.object(self.module, '_load_pages', return_value=(Mock(), list(pages))),
            patch.object(self.module, 'find_director_pages',
                        return_value=[0, 1] if usable_section else None),
            patch.object(self.module, 'slice_pdf', return_value=b'fake-pdf-bytes'),
            patch.object(self.module, 'extract_with_pdf', return_value=extract_result),
            patch.object(self.module, 'registry_put'),
        ]

    def _run(self, org_id, extra_patches=(), **kwargs):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir))
            for p in self._patches(**kwargs):
                stack.enter_context(p)
            for p in extra_patches:
                stack.enter_context(p)
            return self.module.run_pipeline("Example Bhd", pdf_url="https://example.org/report.pdf",
                                            org_id=org_id)

    def test_without_org_id_nothing_is_written_matching_every_existing_caller(self):
        result = self._run(org_id="")
        self.assertFalse((self.snapshot_dir / "runs").exists())
        self.assertEqual(result["status"], "extract_failed")

    def test_with_org_id_the_derived_page_text_is_persisted(self):
        self._run(org_id="ORG00999")
        manifests = list(self.snapshot_dir.glob("runs/*/manifest.json"))
        self.assertEqual(len(manifests), 1)

    def test_a_rejected_candidate_with_no_usable_profiles_section_is_never_persisted(self):
        """Persistence must be gated on a confirmed profiles section, not merely "downloaded
        without exception" - otherwise a multi-candidate run's rejected PDFs would pollute the
        shared store, and "most recent manifest for this org" would usually be a reject."""
        result = self._run(org_id="ORG00999", usable_section=False)
        self.assertEqual(result["status"], "extract_failed")
        self.assertFalse((self.snapshot_dir / "runs").exists())

    def test_two_runs_with_identical_report_text_are_detected_as_unchanged(self):
        from talent_ingest import artifacts
        self._run(org_id="ORG00999")
        self._run(org_id="ORG00999")
        manifests = sorted(self.snapshot_dir.glob("runs/*/manifest.json"), key=lambda p: p.stat().st_mtime)
        self.assertIsNotNone(artifacts.unchanged_since_last_fetch(self.snapshot_dir, manifests[-1]))

    def test_a_store_write_failure_never_breaks_the_pipeline_result(self):
        result = self._run(org_id="ORG00999",
                           extra_patches=[patch.object(self.module, 'save_snapshot',
                                                       side_effect=OSError("disk full"))])
        self.assertEqual(result["status"], "extract_failed")

    def test_a_pdf_with_no_extractable_text_does_not_crash_the_pipeline(self):
        """Every page failing extraction means empty/whitespace derived text - save_snapshot
        correctly refuses that as empty source content; this must be caught, not raised."""
        result = self._run(org_id="ORG00999", pages=("", ""))
        self.assertEqual(result["status"], "extract_failed")
        self.assertFalse((self.snapshot_dir / "runs").exists())


class RunPipelineExtractionReuse(unittest.TestCase):
    """Test reuse of successful extraction results for identical report content."""

    def setUp(self):
        self.module = importlib.import_module('engine_prototype')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snapshot_dir = Path(self.tmp.name)

    def _run(self, extract_mock, registry_mock=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir))
            stack.enter_context(patch.object(self.module, 'fetch_pdf', return_value=Path('fake.pdf')))
            stack.enter_context(patch.object(self.module, '_load_pages',
                                             return_value=(Mock(), ["Board profile page one",
                                                                    "Board profile page two"])))
            stack.enter_context(patch.object(self.module, 'find_director_pages', return_value=[0, 1]))
            stack.enter_context(patch.object(self.module, 'slice_pdf', return_value=b'fake-pdf-bytes'))
            stack.enter_context(patch.object(self.module, 'extract_with_pdf', extract_mock))
            stack.enter_context(patch.object(self.module, 'registry_put', registry_mock or Mock()))
            return self.module.run_pipeline("Example Bhd", pdf_url="https://example.org/report.pdf",
                                            org_id="ORG00999")

    def test_a_second_run_with_unchanged_content_skips_the_paid_extraction_call(self):
        extract_mock = Mock(return_value=({"directors": [{"full_name": "Jane Director"}]}, {}))
        first = self._run(extract_mock)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(extract_mock.call_count, 1)

        second = self._run(extract_mock)
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["data"]["directors"], [{"full_name": "Jane Director"}])
        self.assertEqual(extract_mock.call_count, 1,
                         "extract_with_pdf must not be called again for unchanged content")

    def test_a_reused_result_still_updates_the_registry(self):
        registry_mock = Mock()
        extract_mock = Mock(return_value=({"directors": [{"full_name": "Jane Director"}]}, {}))
        self._run(extract_mock, registry_mock)
        registry_mock.reset_mock()
        self._run(extract_mock, registry_mock)
        registry_mock.assert_called_once()
        _, kwargs = registry_mock.call_args
        self.assertEqual(kwargs.get("method"), "reused-extract")

    def test_a_prior_failed_extraction_is_never_reused(self):
        """0 directors extracted is recorded as a failed attempt - a second run with identical
        content must retry extraction, not silently propagate the same failure forever."""
        extract_mock = Mock(return_value=({"directors": []}, {}))
        first = self._run(extract_mock)
        self.assertEqual(first["status"], "extract_failed")
        extract_mock.assert_called_once()

        self._run(extract_mock)
        self.assertEqual(extract_mock.call_count, 2, "a prior FAILED extraction must never be reused")

    def test_a_reused_extraction_is_itself_recorded_as_a_new_attempt(self):
        """The reuse path must not leave the extraction-attempt history looking like nothing
        happened on the second run - a new 'reused' attempt should exist, linked to the second
        run's own manifest."""
        extract_mock = Mock(return_value=({"directors": [{"full_name": "Jane Director"}]}, {}))
        self._run(extract_mock)
        self._run(extract_mock)
        attempts = [json.loads(p.read_text(encoding="utf-8"))
                   for p in self.snapshot_dir.glob("extractions/*/attempt.json")]
        statuses = sorted(a["status"] for a in attempts)
        self.assertEqual(statuses, ["completed", "reused"])

    def test_a_prior_extraction_older_than_reuse_max_age_hours_is_re_extracted_not_reused(self):
        """Content genuinely unchanged for a long time is real for an annual report - but without
        an age bound this would report an old check as if performed today. REUSE_MAX_AGE_HOURS
        forces a fresh (paid) extraction once that bound is crossed, regardless of content
        match."""
        from talent_ingest import artifacts
        extract_mock = Mock(return_value=({"directors": [{"full_name": "Jane Director"}]}, {}))
        # Patch artifacts.utc_now (not engine_prototype's own imported reference) - it is
        # save_snapshot's internal call, defined and resolved inside talent_ingest.artifacts, that
        # actually stamps the manifest's created_at field this test needs to control.
        with patch.object(artifacts, 'utc_now', return_value="2025-01-01T00:00:00Z"):
            first = self._run(extract_mock)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(extract_mock.call_count, 1)

        second = self._run(extract_mock)  # today's real utc_now() - a year past REUSE_MAX_AGE_HOURS
        self.assertEqual(second["status"], "ok")
        self.assertEqual(extract_mock.call_count, 2,
                         "a year-old matching prior extraction must not be reused past REUSE_MAX_AGE_HOURS")
        self.assertNotIn("reused_from", second)


if __name__ == '__main__':
    unittest.main()
