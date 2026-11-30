"""Test best-effort persistence of Firecrawl captures in the shared source store."""
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def _mock_app(pages_by_path):
    """A fake FirecrawlApp whose .scrape(url, ...) returns markdown keyed by URL path suffix."""
    def scrape(url, formats=None):
        for path, markdown in pages_by_path.items():
            if url.endswith(path):
                return {"markdown": markdown}
        raise RuntimeError("404 not found")
    app = Mock()
    app.scrape.side_effect = scrape
    return app


class ScrapeWithFirecrawlPersistence(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('research_company')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snapshot_dir = Path(self.tmp.name)
        self.env_patcher = patch.dict('os.environ', {'FIRECRAWL_API_KEY': 'test-key'})
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def scrape(self, org_id="", pages_by_path=None, website="https://example.org"):
        pages_by_path = pages_by_path if pages_by_path is not None else {
            "/who-we-are/board-of-directors": "# Board\n\nJane Director, Chair" * 20,
        }
        with patch.object(self.module, 'FirecrawlApp', return_value=_mock_app(pages_by_path)), \
             patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir):
            return self.module.scrape_with_firecrawl(
                website, "Example Bhd", org_id=org_id)

    def test_without_org_id_nothing_is_written_to_the_shared_store(self):
        markdown = self.scrape(org_id="")
        self.assertIn("Jane Director", markdown)
        self.assertFalse((self.snapshot_dir / "runs").exists())

    def test_with_org_id_a_manifest_is_written_for_the_successfully_scraped_page(self):
        markdown = self.scrape(org_id="ORG00999")
        self.assertIn("Jane Director", markdown)
        manifests = list(self.snapshot_dir.glob("runs/*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        data = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(data["org_id"], "ORG00999")
        self.assertEqual(data["status"], "fetched")
        self.assertEqual(len(data["pages"]), 1)
        self.assertTrue(data["pages"][0]["url"].endswith("/who-we-are/board-of-directors"))

    def test_no_website_known_skips_persistence_without_a_warning_every_call(self):
        """phase2_get_people_list calls this with `website or company_name` - when no real
        website is known, that positional value is a company NAME, not a URL. Persistence must
        be skipped outright rather than attempted-and-warned on every such call."""
        markdown = self.scrape(org_id="ORG00999", website="Example Bhd")
        self.assertIn("Jane Director", markdown)
        self.assertFalse((self.snapshot_dir / "runs").exists())

    def test_a_second_identical_scrape_is_detectable_as_unchanged_via_the_shared_helper(self):
        from talent_ingest import artifacts
        self.scrape(org_id="ORG00999")
        self.scrape(org_id="ORG00999")
        manifests = sorted(self.snapshot_dir.glob("runs/*/manifest.json"), key=lambda p: p.stat().st_mtime)
        prior = artifacts.unchanged_since_last_fetch(self.snapshot_dir, manifests[-1])
        self.assertIsNotNone(prior, "identical content across two scrapes must be detected as unchanged")

    def test_a_store_write_failure_never_breaks_the_functions_primary_return_value(self):
        """The manifest write is new, best-effort infrastructure - it must never be allowed to
        take down the actual research run that depends on this function's return value."""
        with patch.object(self.module, 'FirecrawlApp',
                          return_value=_mock_app({"/who-we-are/board-of-directors": "# Board\n\nJane" * 20})), \
             patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir), \
             patch.object(self.module, 'save_snapshot', side_effect=OSError("disk full")):
            markdown = self.module.scrape_with_firecrawl(
                "https://example.org", "Example Bhd", org_id="ORG00999")
        self.assertIn("Jane", markdown)

    def test_org_id_does_not_change_which_pages_are_scraped_or_the_returned_markdown_shape(self):
        pages = {"/who-we-are/board-of-directors": "# Board\n\nJane Director, Chair" * 20}
        without = self.scrape(org_id="", pages_by_path=pages)
        with_org = self.scrape(org_id="ORG00999", pages_by_path=pages)
        self.assertEqual(without, with_org)


if __name__ == '__main__':
    unittest.main()
