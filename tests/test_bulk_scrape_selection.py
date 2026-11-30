import unittest
from scripts.bulk_scrape_rosters import resolve_batch, scan_label, slugify


class BatchSelection(unittest.TestCase):
    def setUp(self):
        self.orgs = [
            {"org_id": "ORG1", "name": "Malaysia", "website": "https://one.example"},
            {"org_id": "ORG2", "name": "Malaysia", "website": "https://two.example"},
            {"org_id": "ORG3", "name": "Company", "full_name": "Company", "website": "https://three.example"},
        ]

    def test_unrelated_duplicate_does_not_block_selected_company(self):
        jobs, skipped = resolve_batch(self.orgs, ["Company"])
        self.assertEqual(jobs, [("Company", "https://three.example", "ORG3", "")])
        self.assertEqual(skipped, [])

    def test_selected_ambiguous_name_requires_explicit_id(self):
        with self.assertRaisesRegex(ValueError, "ORG1, ORG2"):
            resolve_batch(self.orgs, ["Malaysia"])

    def test_id_disambiguates_name(self):
        jobs, _ = resolve_batch(self.orgs, ["ORG2"])
        self.assertEqual(jobs[0][:3], ("Malaysia (ORG2)", "https://two.example", "ORG2"))

    def test_repeated_name_and_id_are_scraped_once(self):
        jobs, _ = resolve_batch(self.orgs, ["Company", "ORG3", "Company"])
        self.assertEqual(len(jobs), 1)

    def test_missing_organisation_and_website_are_reported(self):
        jobs, skipped = resolve_batch(self.orgs + [{"org_id": "ORG4", "name": "No website"}], ["Unknown", "ORG4"])
        self.assertEqual(jobs, [])
        self.assertEqual(skipped, ["Unknown", "ORG4"])

    def test_duplicate_org_id_does_not_silently_pick_record(self):
        with self.assertRaises(ValueError):
            resolve_batch(self.orgs + [{"org_id": "ORG3", "name": "Other"}], ["ORG3"])

    def test_dry_run_needs_no_api_key_and_never_scrapes(self):
        import tempfile
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from scripts import bulk_scrape_rosters as bulk
        with tempfile.TemporaryDirectory() as temp:
            batch = Path(temp) / "batch.txt"
            batch.write_text("\ufeffORG3\n", encoding="utf-8")
            with patch.object(sys, "argv", ["bulk", "--batch", str(batch), "--dry-run"]), \
                 patch.object(bulk, "FC_KEY", None), \
                 patch("talent_ingest.pocketbase.load_snapshot", return_value={"collections": {"organisations": self.orgs}}), \
                 patch.object(bulk, "_fc_request", side_effect=AssertionError("paid request")):
                self.assertEqual(bulk.main(), 0)


class ScanLabels(unittest.TestCase):
    """Short names are not unique; the capture folder and manifest label must be."""

    def setUp(self):
        self.orgs = [
            {"org_id": "ORG1", "name": "Malaysia", "full_name": "Alpha Insurance (Malaysia) Berhad", "website": "https://a.example"},
            {"org_id": "ORG2", "name": "Malaysia", "full_name": "Beta Assurance (Malaysia) Berhad", "website": "https://b.example"},
            {"org_id": "ORG3", "name": "LTAT", "full_name": "Lembaga Tabung Angkatan Tentera", "website": "https://c.example"},
            {"org_id": "ORG4", "name": "Same", "full_name": "Same", "website": "https://d.example"},
            {"org_id": "ORG5", "name": "Same", "full_name": "Same", "website": "https://e.example"},
        ]

    def label(self, oid):
        return scan_label(next(o for o in self.orgs if o["org_id"] == oid), self.orgs)

    def test_a_unique_short_name_is_kept_so_existing_captures_keep_their_folder(self):
        self.assertEqual(self.label("ORG3"), "LTAT")

    def test_a_shared_short_name_falls_back_to_the_full_legal_name(self):
        self.assertEqual(self.label("ORG1"), "Alpha Insurance (Malaysia) Berhad")
        self.assertEqual(self.label("ORG2"), "Beta Assurance (Malaysia) Berhad")

    def test_names_that_are_shared_in_every_form_get_the_org_id(self):
        self.assertEqual(self.label("ORG4"), "Same (ORG4)")
        self.assertEqual(self.label("ORG5"), "Same (ORG5)")

    def test_no_two_organisations_share_a_capture_folder(self):
        slugs = [slugify(self.label(o["org_id"])) for o in self.orgs]
        self.assertEqual(len(slugs), len(set(slugs)))

    def test_a_short_name_that_is_another_organisations_full_name_is_not_unique(self):
        orgs = [{"org_id": "A", "name": "Maybank", "full_name": "Malayan Banking Berhad (Maybank)"},
                {"org_id": "B", "name": "Malayan Banking Berhad (Maybank)", "full_name": "Malayan Banking Berhad"}]
        labels = [scan_label(o, orgs) for o in orgs]
        self.assertEqual(len(labels), len(set(labels)))
        self.assertEqual(len({slugify(x) for x in labels}), 2)

    def test_resolved_jobs_carry_the_unique_label(self):
        jobs, _ = resolve_batch(self.orgs, ["ORG1", "ORG2"])
        self.assertEqual([j[0] for j in jobs], ["Alpha Insurance (Malaysia) Berhad", "Beta Assurance (Malaysia) Berhad"])
