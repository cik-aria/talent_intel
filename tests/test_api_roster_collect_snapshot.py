"""Unit tests for api_roster_collect.py's new persistence into the shared content-addressed
source store (talent_ingest.artifacts / var/ingestion), and for the non-destructive fix to
_fc_scrape's 15,000-char truncation (full content is now persisted even though the model still
only sees a capped excerpt).

No real Anthropic or Firecrawl calls - anthropic.Anthropic and requests.post are mocked
throughout.
"""
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class _Block:
    def __init__(self, type_, **kw):
        self.type = type_
        self._kw = kw
        for k, v in kw.items():
            setattr(self, k, v)

    def model_dump(self):
        return {"type": self.type, **self._kw}


class _Usage:
    input_tokens = 10
    output_tokens = 5
    cache_read_input_tokens = 0
    cache_creation_input_tokens = 0


class _Resp:
    def __init__(self, content):
        self.content = content
        self.usage = _Usage()


FINALIZE_INPUT = {"company_status": "ok", "status_note": "ok", "as_at": "2026-09-11",
                  "sources": ["https://example.org/board"], "notes": "", "roster": []}


def _fc_scrape_response(markdown):
    resp = Mock()
    resp.ok = True
    resp.json.return_value = {"data": {"markdown": markdown}}
    return resp


class FcScrapePersistence(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('api_roster_collect')

    def test_without_a_sink_behaviour_is_unchanged_from_before(self):
        with patch.object(self.module.requests, 'post',
                          return_value=_fc_scrape_response("x" * 20000)):
            result = self.module._fc_scrape("https://example.org/board")
        self.assertEqual(len(result), 15000)

    def test_with_a_sink_the_full_untruncated_content_is_captured_even_though_the_return_value_stays_capped(self):
        sink = []
        with patch.object(self.module.requests, 'post',
                          return_value=_fc_scrape_response("x" * 20000)):
            result = self.module._fc_scrape("https://example.org/board", pages_sink=sink)
        self.assertEqual(len(result), 15000, "the model-facing return value must stay capped")
        self.assertEqual(len(sink), 1)
        self.assertEqual(len(sink[0]["content"]), 20000, "the sink must hold the FULL content, not the capped copy")
        self.assertEqual(sink[0]["url"], "https://example.org/board")

    def test_an_error_response_is_not_added_to_the_sink(self):
        sink = []
        error_resp = Mock(ok=False, status_code=500, text="server error")
        with patch.object(self.module.requests, 'post', return_value=error_resp):
            result = self.module._fc_scrape("https://example.org/board", pages_sink=sink)
        self.assertTrue(result.startswith("ERROR"))
        self.assertEqual(sink, [])


class CollectRosterPersistence(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('api_roster_collect')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.snapshot_dir = Path(self.tmp.name)

    def _run_collect(self, org_id, website):
        scrape_block = _Block("tool_use", id="tu1", name="firecrawl_scrape",
                              input={"url": "https://example.org/board"})
        finalize_block = _Block("tool_use", id="tu2", name="finalize_roster", input=FINALIZE_INPUT)
        client = Mock()
        client.messages.create.side_effect = [_Resp([scrape_block]), _Resp([finalize_block])]
        with patch.object(self.module.anthropic, 'Anthropic', return_value=client), \
             patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir), \
             patch.object(self.module, '_company_org_id', return_value=org_id), \
             patch.object(self.module, '_org_website', return_value=website), \
             patch.object(self.module.requests, 'post',
                          return_value=_fc_scrape_response("# Board\nJane Director" * 50)):
            return self.module.collect_roster("Example Bhd")

    def test_a_manifest_is_written_when_org_id_and_website_are_both_known(self):
        result = self._run_collect(org_id="ORG00999", website="https://example.org")
        self.assertEqual(result["company_status"], "ok")
        manifests = list(self.snapshot_dir.glob("runs/*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        data = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(data["org_id"], "ORG00999")
        self.assertEqual(data["pages"][0]["chars"], len("# Board\nJane Director" * 50),
                         "the persisted page must hold the full scraped content, not the 15,000-char cap")

    def test_nothing_is_written_when_org_id_is_unknown(self):
        self._run_collect(org_id="", website="https://example.org")
        self.assertFalse((self.snapshot_dir / "runs").exists())

    def test_nothing_is_written_when_website_is_unknown(self):
        self._run_collect(org_id="ORG00999", website="")
        self.assertFalse((self.snapshot_dir / "runs").exists())

    def test_a_store_write_failure_never_breaks_collection(self):
        scrape_block = _Block("tool_use", id="tu1", name="firecrawl_scrape",
                              input={"url": "https://example.org/board"})
        finalize_block = _Block("tool_use", id="tu2", name="finalize_roster", input=FINALIZE_INPUT)
        client = Mock()
        client.messages.create.side_effect = [_Resp([scrape_block]), _Resp([finalize_block])]
        with patch.object(self.module.anthropic, 'Anthropic', return_value=client), \
             patch.object(self.module, 'SNAPSHOT_DIR', self.snapshot_dir), \
             patch.object(self.module, '_company_org_id', return_value="ORG00999"), \
             patch.object(self.module, '_org_website', return_value="https://example.org"), \
             patch.object(self.module, 'save_snapshot', side_effect=OSError("disk full")), \
             patch.object(self.module.requests, 'post',
                          return_value=_fc_scrape_response("# Board\nJane")):
            result = self.module.collect_roster("Example Bhd")
        self.assertEqual(result["company_status"], "ok")


if __name__ == '__main__':
    unittest.main()
