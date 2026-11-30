"""Regression tests for scripts/validate_evidence.py - the standalone check that every extracted
row's evidence quote/offset/hash genuinely matches the immutable source blob on disk. These guard
the gap found during review: 'no_hash_or_quote' (evidence missing sha256/quote entirely) was being
counted but never treated as a failure, so a row that silently lost its evidence link would pass
validation uncounted - defeating the point of a validator whose whole job is catching exactly that."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import validate_evidence as ve  # noqa: E402


def write_result(results_dir, run_id, data):
    path = results_dir / run_id / 'result.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def write_blob(root, content):
    import hashlib
    raw = content.encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    blob = root / 'var' / 'ingestion' / 'blobs' / digest / 'document.md'
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(raw)
    return digest


class ValidateEvidence(unittest.TestCase):
    def test_exact_offset_and_verbatim_quote_both_pass(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            digest = write_blob(root, 'Jane Example\n\nChairman\n')
            write_result(root / 'results', 'r1', {
                'org_id': 'ORG1', 'adapter': 'markdown-roster-cards-v1',
                'rows': [{'source_display_name': 'Jane', 'evidence': [
                    {'sha256': digest, 'start_char': 0, 'end_char': 12, 'quote': 'Jane Example'}]}]})
            summary = ve.run(root / 'results', root)
            self.assertEqual(summary['failure_count'], 0)
            self.assertEqual(summary['evidence_status_counts'], {'exact_offset_match': 1})

    def test_offset_mismatch_is_a_failure(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            digest = write_blob(root, 'Jane Example\n\nChairman\n')
            write_result(root / 'results', 'r1', {
                'org_id': 'ORG1', 'adapter': 'markdown-roster-cards-v1',
                'rows': [{'source_display_name': 'Jane', 'evidence': [
                    {'sha256': digest, 'start_char': 0, 'end_char': 12, 'quote': 'Wrong Quote!'}]}]})
            summary = ve.run(root / 'results', root)
            self.assertEqual(summary['failure_count'], 1)
            self.assertEqual(summary['failures'][0]['status'], 'offset_mismatch')

    def test_cimb_adapter_label_does_not_exempt_missing_source(self):
        # The CIMB structured-feed adapter legitimately has no blob-quote evidence (it
        # cross-references raw/selected manifests instead, checked elsewhere) - this must not
        # count as a validation failure.
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_result(root / 'results', 'r1', {
                'org_id': 'ORG00417', 'adapter': 'cimb-leadership-v1',
                'rows': [{'source_display_name': 'Datuk X', 'evidence':
                          {'raw_manifest': 'x', 'raw_sha256': 'y'}}]})
            summary = ve.run(root / 'results', root)
            self.assertEqual(summary['failure_count'], 1)
            self.assertEqual(summary['failures'][0]['status'], 'structured_replay_failed')

    def test_non_cimb_row_missing_hash_or_quote_is_a_failure(self):
        # This is the gap the review found: if any adapter OTHER than CIMB produces evidence with
        # no sha256/quote, that means a row silently lost its evidence link - it must fail, not
        # blend into the same bucket CIMB's legitimate structural evidence uses.
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_result(root / 'results', 'r1', {
                'org_id': 'ORG1', 'adapter': 'markdown-roster-cards-v1',
                'rows': [{'source_display_name': 'Jane', 'evidence': [{'start_char': 0, 'end_char': 5}]}]})
            summary = ve.run(root / 'results', root)
            self.assertEqual(summary['failure_count'], 1)
            self.assertEqual(summary['failures'][0]['status'], 'no_hash_or_quote')

    def test_empty_evidence_is_not_silently_skipped(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_result(root / 'results', 'r1', {'org_id': 'ORG1', 'rows': [
                {'source_display_name': 'Jane', 'evidence': []}]})
            self.assertEqual(ve.run(root / 'results', root)['failure_count'], 1)

    def test_missing_blob_is_a_failure(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_result(root / 'results', 'r1', {
                'org_id': 'ORG1', 'adapter': 'markdown-roster-cards-v1',
                'rows': [{'source_display_name': 'Jane', 'evidence': [
                    {'sha256': 'f' * 64, 'start_char': 0, 'end_char': 4, 'quote': 'Jane'}]}]})
            summary = ve.run(root / 'results', root)
            self.assertEqual(summary['failure_count'], 1)
            self.assertEqual(summary['failures'][0]['status'], 'blob_missing')


if __name__ == '__main__':
    unittest.main()
