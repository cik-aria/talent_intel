import copy
import unittest
from unittest.mock import patch

from scripts.rehearse_leadership_extraction import _manifest_path, _validate_review, process_endpoint


class LeadershipExtractionRehearsalTests(unittest.TestCase):
    def row(self):
        return {"company_id": "cid", "org_id": "ORG1", "group": "group_a", "url": "https://example.test/board",
                "manifest": "manifest.json", "fetched_at": "2026-09-21T00:00:00Z", "sha256": "a" * 64,
                "verdict": "board", "verification_status": "verified_endpoint", "semantic_verified": True,
                "evidence": {"title_headings": ["Board"], "quote": "Alice Example", "quote_start": 22, "quote_end": 35}}

    def bundle(self, company="Example Berhad", org_id="ORG1"):
        content = "<html><h1>Board</h1>xxAlice Example</html>"
        return {"company": company, "org_id": org_id, "website": "https://example.test",
                "pages": [{"url": "https://example.test/board", "fetched_at": "2026-09-21T00:00:00Z",
                           "sha256": "a" * 64, "content": content}]}

    def org(self):
        return {"id": "cid", "org_id": "ORG1", "name": "Example Berhad", "website": "https://example.test"}

    @patch("scripts.rehearse_leadership_extraction.extract_local")
    @patch("scripts.rehearse_leadership_extraction.load_snapshot")
    def test_meaningful_html_is_explicitly_held(self, load, extract):
        load.return_value = self.bundle()
        extract.return_value = {"adapter": "markdown-roster-cards-v1", "status": "candidates_extracted", "rows": [{"source_display_name": "Alice Example"}]}
        result = process_endpoint(self.row(), self.org())
        self.assertEqual("unsupported_html_capture", result["reason"])
        self.assertEqual(0, result["candidate_count"])
        self.assertEqual(1, result["extractor_candidate_count"])
        self.assertTrue(result["needs_adapter"])

    @patch("scripts.rehearse_leadership_extraction.load_snapshot")
    def test_tampered_review_hash_is_held(self, load):
        load.return_value = self.bundle()
        row = self.row(); row["sha256"] = "b" * 64
        result = process_endpoint(row, self.org())
        self.assertIn("source clock or hash mismatch", result["reason"])

    @patch("scripts.rehearse_leadership_extraction.load_snapshot")
    def test_source_company_mismatch_is_held(self, load):
        load.return_value = self.bundle(company="Other Company")
        result = process_endpoint(self.row(), self.org())
        self.assertIn("source company mismatch", result["reason"])

    @patch("scripts.rehearse_leadership_extraction.load_snapshot")
    def test_source_website_mismatch_is_held(self, load):
        bundle = self.bundle()
        bundle["website"] = "https://other.test"
        load.return_value = bundle
        result = process_endpoint(self.row(), self.org())
        self.assertIn("source website mismatch", result["reason"])

    @patch("scripts.rehearse_leadership_extraction.extract_local")
    @patch("scripts.rehearse_leadership_extraction.load_snapshot")
    def test_group_b_evidence_list_shape_is_checked(self, load, extract):
        load.return_value = self.bundle()
        extract.return_value = {"adapter": "markdown-roster-cards-v1", "status": "held", "rows": []}
        row = self.row(); row["group"] = "group_b"
        row["evidence"] = [{"kind": "company", "quote": "Board", "quote_start": 10, "quote_end": 15},
                           {"kind": "role_heading", "quote": "Alice Example", "quote_start": 22, "quote_end": 35}]
        result = process_endpoint(row, self.org())
        self.assertEqual("unsupported_html_capture", result["reason"])

    def test_manifest_escape_and_unknown_group_are_rejected(self):
        row = self.row(); row["group"] = "group_a"; row["manifest"] = "../outside/manifest.json"
        with self.assertRaisesRegex(ValueError, "escapes review group"):
            _manifest_path(row, ".")
        row["group"] = "group_c"; row["manifest"] = "captures/runs/x/manifest.json"
        with self.assertRaisesRegex(ValueError, "unknown review group"):
            _manifest_path(row, ".")

    def test_duplicate_verified_endpoint_is_rejected(self):
        row = self.row()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            _validate_review({"rows": [copy.deepcopy(row) for _ in range(19)]})

    def test_pending_rows_are_not_accepted_as_verified_set(self):
        rows = [self.row() for _ in range(18)]
        pending = self.row(); pending.update(verification_status="captured_pending", semantic_verified=False)
        with self.assertRaisesRegex(ValueError, "expected 19"):
            _validate_review({"rows": rows + [pending]})


if __name__ == "__main__":
    unittest.main()
