"""Source snapshots must be reproducible without credentials or network."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 11, 12, tzinfo=timezone.utc)


class SourceSnapshots(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / "talent_ingest" / "artifacts.py").exists(),
                        "Source snapshot module is not implemented")
        from talent_ingest import artifacts
        self.store = artifacts
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def save(self, **overrides):
        args = dict(company="Example", org_id="ORG_TEST", website="https://example.org",
                    pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                            "fetched_at": "2026-09-11T11:00:00Z"}], failures=[])
        args.update(overrides)
        return self.store.save_snapshot(self.root, **args)

    def test_two_runs_preserve_both_versions(self):
        first = self.save()
        second = self.save(pages=[{"url": "https://example.org/board", "content": "New Person",
                                  "fetched_at": "2026-09-11T11:05:00Z"}])
        self.assertNotEqual(first, second)
        self.assertIn("Example Person", self.store.load_snapshot(first, now=NOW)["pages"][0]["content"])
        self.assertEqual("New Person", self.store.load_snapshot(second, now=NOW)["pages"][0]["content"])

    def test_stale_sources_rejected_online_but_replay_preserves_date(self):
        path = self.save(pages=[{"url": "https://example.org/board", "content": "Old Person",
                                "fetched_at": "2026-08-01T00:00:00Z"}])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.store.load_snapshot(path, now=NOW)
        bundle = self.store.load_snapshot(path, now=NOW, require_fresh=False)
        self.assertEqual(bundle["observed_at"], "2026-08-01T00:00:00Z")

    def test_corrupt_blob_rejected(self):
        path = self.save()
        data = json.loads(path.read_text(encoding="utf-8"))
        blob = self.root / "blobs" / data["pages"][0]["sha256"] / "document.md"
        blob.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "hash"):
            self.store.load_snapshot(path, now=NOW)

    def test_partial_snapshot_is_not_ready(self):
        path = self.save(failures=[{"url": "https://example.org/management", "error": "timeout"}])
        with self.assertRaisesRegex(ValueError, "partial"):
            self.store.load_snapshot(path, now=NOW)

    def test_failed_snapshot_replay_preserves_errors(self):
        path = self.save(pages=[], failures=[{"url": "https://example.org/board", "error": "HTTP 503"}])
        with self.assertRaises(ValueError):
            self.store.load_snapshot(path, now=NOW)
        bundle = self.store.load_snapshot(path, now=NOW, require_fresh=False, allow_partial=True)
        self.assertIsNone(bundle["observed_at"])
        self.assertEqual(bundle["failures"][0]["error"], "HTTP 503")
        run = subprocess.run([sys.executable, "-S", "-B", "-m", "talent_ingest.cli", "replay",
                              "--manifest", str(path), "--offline"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(json.loads(run.stdout)["failures"][0]["error"], "HTTP 503")

    def test_missing_timestamp_rejected_without_writing(self):
        with self.assertRaisesRegex(ValueError, "timestamp|fetched_at"):
            self.save(pages=[{"url": "https://example.org/board", "content": "Example"}])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_future_timestamp_rejected(self):
        path = self.save(pages=[{"url": "https://example.org/board", "content": "Example",
                                "fetched_at": "2027-01-01T00:00:00Z"}])
        with self.assertRaisesRegex(ValueError, "future"):
            self.store.load_snapshot(path, now=NOW)

    def test_chunks_preserve_every_character_and_tail(self):
        text = "# Management\n" + "a" * 13000 + "\nTail Person CFO"
        chunks = self.store.chunk_text(text, max_chars=12000)
        self.assertEqual("".join(chunk["content"] for chunk in chunks), text)
        self.assertTrue(all(len(chunk["content"]) <= 12000 for chunk in chunks))
        self.assertIn("Tail Person CFO", chunks[-1]["content"])

    def test_oversized_message_fails_explicitly(self):
        bundle = {"website": "https://example.org", "observed_at": "2026-09-11T11:00:00Z",
                  "pages": [{"url": "https://example.org/board", "content": "x" * 1000,
                             "fetched_at": "2026-09-11T11:00:00Z"}]}
        with self.assertRaisesRegex(ValueError, "budget"):
            self.store.build_source_message("Example", bundle, max_chars=500)

    def test_cli_replay_requires_no_site_packages_and_changes_no_files(self):
        path = self.save(pages=[{"url": "https://example.org/board", "content": "Example",
                                 "fetched_at": "2020-01-01T00:00:00Z"}])
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        run = subprocess.run([sys.executable, "-S", "-B", "-m", "talent_ingest.cli", "replay",
                              "--manifest", str(path), "--offline"], cwd=ROOT,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["mode"], "offline_replay")
        self.assertEqual(report["observed_at"], "2020-01-01T00:00:00Z")
        self.assertFalse(report["verified_current"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})


class ContentReuseDetection(unittest.TestCase):
    """Test source-content comparison for extraction reuse.
    
    Matching source content does not by itself establish a reusable extraction."""

    def setUp(self):
        from talent_ingest import artifacts
        self.store = artifacts
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def save(self, **overrides):
        args = dict(company="Example", org_id="ORG_TEST", website="https://example.org",
                    pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                            "fetched_at": "2026-09-11T11:00:00Z"}], failures=[])
        args.update(overrides)
        return self.store.save_snapshot(self.root, **args)

    def test_identical_content_on_a_second_fetch_is_detected_as_unchanged(self):
        self.save()
        second = self.save(pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                                   "fetched_at": "2026-09-12T11:00:00Z"}])
        prior = self.store.unchanged_since_last_fetch(self.root, second)
        self.assertIsNotNone(prior)
        self.assertEqual(prior["org_id"], "ORG_TEST")

    def test_different_content_is_not_reported_unchanged(self):
        self.save()
        second = self.save(pages=[{"url": "https://example.org/board", "content": "# Board\nNew Person",
                                   "fetched_at": "2026-09-12T11:00:00Z"}])
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second))

    def test_a_source_url_added_or_removed_counts_as_changed_even_if_shared_urls_match(self):
        self.save()
        second = self.save(pages=[
            {"url": "https://example.org/board", "content": "# Board\nExample Person",
             "fetched_at": "2026-09-12T11:00:00Z"},
            {"url": "https://example.org/management", "content": "# Management\nSomeone",
             "fetched_at": "2026-09-12T11:00:00Z"},
        ])
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second))

    def test_no_prior_manifest_is_not_reported_unchanged(self):
        only = self.save()
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, only))

    def test_a_matching_prior_manifest_older_than_max_age_hours_is_not_reused(self):
        """Content genuinely unchanged for a long time is real (an annual report, once
        published, often never changes) - but without an age bound, byte-identical content from
        years ago would silently let a check today be reported as equivalent to a fresh
        verification. This is the same "old evidence becomes fresh by being read today" failure
        load_snapshot's freshness gate exists to prevent elsewhere in this module."""
        with patch("talent_ingest.artifacts.utc_now", return_value="2025-01-01T00:00:00Z"):
            self.save()
        second = self.save(pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                                   "fetched_at": "2026-09-12T11:00:00Z"}])
        now = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
        # Unbounded (the default): the year-old manifest still matches.
        self.assertIsNotNone(self.store.unchanged_since_last_fetch(self.root, second))
        # Bounded to 24h: that same year-old manifest must not count as a basis for reuse.
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second, max_age_hours=24, now=now))

    def test_a_partial_prior_run_is_never_used_as_the_reuse_basis(self):
        """A prior run that failed to fetch everything is not proof the org's content is stable -
        it never captured the full picture to compare against."""
        self.save(failures=[{"url": "https://example.org/management", "error": "timeout"}])
        second = self.save(pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                                   "fetched_at": "2026-09-12T11:00:00Z"}])
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second))

    def test_a_partial_current_run_is_never_reported_unchanged_even_if_hashes_would_match(self):
        """The run being checked must itself be fully successful - a partial fetch is not a valid
        basis for skipping extraction, regardless of what matches."""
        self.save()
        second = self.save(pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                                   "fetched_at": "2026-09-12T11:00:00Z"}],
                           failures=[{"url": "https://example.org/management", "error": "timeout"}])
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second))

    def test_the_most_recent_matching_prior_manifest_is_selected_when_several_exist(self):
        self.save(pages=[{"url": "https://example.org/board", "content": "Oldest",
                          "fetched_at": "2026-09-01T11:00:00Z"}])
        self.save(pages=[{"url": "https://example.org/board", "content": "Middle",
                          "fetched_at": "2026-09-05T11:00:00Z"}])
        latest = self.save(pages=[{"url": "https://example.org/board", "content": "Middle",
                                   "fetched_at": "2026-09-10T11:00:00Z"}])
        prior = self.store.unchanged_since_last_fetch(self.root, latest)
        self.assertIsNotNone(prior)
        self.assertEqual(prior["pages"][0]["fetched_at"], "2026-09-05T11:00:00Z")

    def test_a_different_producers_interleaved_manifest_for_the_same_org_is_skipped_over(self):
        """var/ingestion/runs/ is a SHARED store: several different scripts write manifests for
        the same org_id, each fetching a different URL set (a company website scrape vs. a single
        annual-report PDF, say). The most RECENT manifest for this org is routinely a different
        producer's different URL set, not a prior attempt at the same content - "most recent for
        this org" alone must not be mistaken for "most recent prior attempt at THIS content"."""
        self.save(pages=[{"url": "https://example.org/board", "content": "Board roster v1",
                          "fetched_at": "2026-09-01T11:00:00Z"}])
        # A different producer (e.g. engine_prototype fetching an annual report PDF) writes a
        # manifest for the SAME org with a completely different URL, more recently.
        self.save(pages=[{"url": "https://example.org/annual-report-2026.pdf", "content": "Report text",
                          "fetched_at": "2026-09-05T11:00:00Z"}])
        current = self.save(pages=[{"url": "https://example.org/board", "content": "Board roster v1",
                                    "fetched_at": "2026-09-10T11:00:00Z"}])
        prior = self.store.unchanged_since_last_fetch(self.root, current)
        self.assertIsNotNone(prior, "must look past the interleaved different-URL-set manifest to "
                                     "find the actual matching prior attempt at this content")
        self.assertEqual(prior["pages"][0]["fetched_at"], "2026-09-01T11:00:00Z")

    def test_a_different_org_s_matching_content_is_never_treated_as_reusable(self):
        self.save(org_id="ORG_OTHER", pages=[{"url": "https://example.org/board",
                                              "content": "# Board\nExample Person",
                                              "fetched_at": "2026-09-11T11:00:00Z"}])
        second = self.save(org_id="ORG_TEST", pages=[{"url": "https://example.org/board",
                                                       "content": "# Board\nExample Person",
                                                       "fetched_at": "2026-09-12T11:00:00Z"}])
        self.assertIsNone(self.store.unchanged_since_last_fetch(self.root, second))


class ExtractionAttemptTracking(unittest.TestCase):
    """record_extraction_attempt()/find_reusable_extraction() - the missing second half
    unchanged_since_last_fetch()'s docstring calls out: a matching source manifest alone does not
    mean extraction against it ever succeeded, or was even attempted. These two functions let a
    caller record what happened and later look it up, without touching
    talent_ingest.deterministic's own already-tested inline convention for the CIMB adapter."""

    def setUp(self):
        from talent_ingest import artifacts
        self.store = artifacts
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def save(self, **overrides):
        args = dict(company="Example", org_id="ORG_TEST", website="https://example.org",
                    pages=[{"url": "https://example.org/board", "content": "# Board\nExample Person",
                            "fetched_at": "2026-09-11T11:00:00Z"}], failures=[])
        args.update(overrides)
        return self.store.save_snapshot(self.root, **args)

    def test_a_completed_attempt_against_the_same_manifest_is_found(self):
        manifest_path = self.save()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.store.record_extraction_attempt(self.root, source_manifest=manifest_path,
                                             org_id="ORG_TEST", method="test-extractor",
                                             status="completed", result={"people": ["Jane"]})
        found = self.store.find_reusable_extraction(self.root, manifest)
        self.assertIsNotNone(found)
        self.assertEqual(found["result"]["people"], ["Jane"])

    def test_a_failed_attempt_is_never_returned_by_default(self):
        manifest_path = self.save()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.store.record_extraction_attempt(self.root, source_manifest=manifest_path,
                                             org_id="ORG_TEST", method="test-extractor",
                                             status="failed", error="0 people extracted")
        self.assertIsNone(self.store.find_reusable_extraction(self.root, manifest))

    def test_no_attempt_at_all_is_not_reusable(self):
        manifest_path = self.save()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertIsNone(self.store.find_reusable_extraction(self.root, manifest))

    def test_an_attempt_against_a_different_manifest_is_not_matched(self):
        manifest_path = self.save()
        other_manifest_path = self.save(pages=[{"url": "https://example.org/board", "content": "Different",
                                                 "fetched_at": "2026-09-12T11:00:00Z"}])
        other_manifest = json.loads(other_manifest_path.read_text(encoding="utf-8"))
        self.store.record_extraction_attempt(self.root, source_manifest=manifest_path,
                                             org_id="ORG_TEST", method="test-extractor",
                                             status="completed", result={"people": ["Jane"]})
        self.assertIsNone(self.store.find_reusable_extraction(self.root, other_manifest))

    def test_the_most_recent_completed_attempt_is_returned_when_several_exist(self):
        manifest_path = self.save()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        with patch("talent_ingest.artifacts.utc_now", return_value="2026-09-11T11:00:00Z"):
            self.store.record_extraction_attempt(self.root, source_manifest=manifest_path,
                                                 org_id="ORG_TEST", method="test-extractor",
                                                 status="completed", result={"people": ["Old"]})
        with patch("talent_ingest.artifacts.utc_now", return_value="2026-09-12T11:00:00Z"):
            self.store.record_extraction_attempt(self.root, source_manifest=manifest_path,
                                                 org_id="ORG_TEST", method="test-extractor",
                                                 status="completed", result={"people": ["New"]})
        found = self.store.find_reusable_extraction(self.root, manifest)
        self.assertEqual(found["result"]["people"], ["New"])

    def test_full_reuse_chain_content_unchanged_then_a_prior_completed_extraction_is_found(self):
        """The intended composition: fetch, persist, check unchanged_since_last_fetch, then check
        find_reusable_extraction against whatever manifest that returned."""
        first_manifest_path = self.save()
        self.store.record_extraction_attempt(self.root, source_manifest=first_manifest_path,
                                             org_id="ORG_TEST", method="test-extractor",
                                             status="completed", result={"people": ["Jane"]})
        second_manifest_path = self.save(pages=[{"url": "https://example.org/board",
                                                  "content": "# Board\nExample Person",
                                                  "fetched_at": "2026-09-12T11:00:00Z"}])
        prior = self.store.unchanged_since_last_fetch(self.root, second_manifest_path)
        self.assertIsNotNone(prior)
        found = self.store.find_reusable_extraction(self.root, prior)
        self.assertIsNotNone(found)
        self.assertEqual(found["result"]["people"], ["Jane"])


if __name__ == "__main__":
    unittest.main()
