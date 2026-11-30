"""Standalone evidence-integrity validation for local roster extraction output.

Re-opens the immutable hashed source blobs on disk (var/ingestion/blobs/<sha256>/document.md) -
never the in-memory copy an extraction run held - and checks, for every evidence record attached
to every extracted row:

  1. The declared sha256 for the source page matches a hash freshly recomputed over the blob's
     current bytes on disk (detects a stale/wrong hash reference or blob drift).
  2. Where the evidence carries exact character offsets (start_char/end_char - the generic
     roster-template adapter), the substring of the blob at those offsets is byte-for-byte
     identical to the recorded 'quote' (detects an offset bug or a quote that was paraphrased/
     hand-edited rather than sliced from source).
  3. Where the evidence carries only a quote with no offsets (the BNM board adapter - its pattern
     match does not carry positions through), the quote must still appear verbatim in the blob
     (a weaker but still real check: the text truly exists in that exact source).

CIMB rows are re-derived from selected and raw manifests using build_result;
merely naming the adapter is never an exemption. Its replay also checks freshness.
For other adapters this is an integrity audit, not identity/scope certification;
verify_local_candidates performs fresh manifest binding and candidate replay.

Run: python scripts/validate_evidence.py [--results-dir var/ingestion/local_rosters]
Exits non-zero if any row fails, so it can gate a reprocessing run.
"""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from talent_ingest.deterministic import build_result


def blob_path(root, sha256):
    return root / 'var' / 'ingestion' / 'blobs' / sha256 / 'document.md'


def validate_evidence_entry(root, evidence, cache):
    """Return (status, detail) for one evidence dict. status is one of:
    'exact_offset_match', 'quote_found_no_offsets', 'hash_mismatch', 'offset_mismatch',
    'quote_not_found', 'blob_missing', 'no_hash_or_quote'."""
    if not isinstance(evidence, dict):
        return 'no_hash_or_quote', 'invalid evidence object'
    sha256 = evidence.get('sha256')
    quote = evidence.get('quote')
    if not isinstance(sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', sha256) or not isinstance(quote, str) or not quote:
        return 'no_hash_or_quote', 'evidence lacks sha256/quote (non-blob-quote adapter, e.g. CIMB)'
    if sha256 not in cache:
        path = blob_path(root, sha256)
        if not path.exists():
            cache[sha256] = None
        else:
            raw = path.read_bytes()
            cache[sha256] = (raw, hashlib.sha256(raw).hexdigest())
    entry = cache[sha256]
    if entry is None:
        return 'blob_missing', f'no blob at {blob_path(root, sha256)}'
    raw, actual_hash = entry
    if actual_hash != sha256:
        return 'hash_mismatch', f'declared {sha256} != recomputed {actual_hash}'
    content = raw.decode('utf-8')
    start, end = evidence.get('start_char'), evidence.get('end_char')
    if start is not None or end is not None:
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content):
            return 'offset_mismatch', 'invalid character offsets'
        actual = content[start:end]
        if actual == quote:
            return 'exact_offset_match', None
        return 'offset_mismatch', f'blob[{start}:{end}] != recorded quote (expected {quote!r}, got {actual!r})'
    if quote in content:
        return 'quote_found_no_offsets', None
    return 'quote_not_found', f'quote not found verbatim in blob {sha256}'


def iter_evidence(row):
    evidence = row.get('evidence')
    if evidence is None:
        return
    if isinstance(evidence, list):
        yield from evidence
    else:
        yield evidence


def run(results_dir, root=ROOT):
    """Validate every result.json under results_dir against the blob store under root. Returns
    the summary dict; pure of argv/stdout so tests can exercise it directly against a throwaway
    results_dir/root pair."""
    cache = {}
    status_counts = Counter()
    failures = []
    orgs_checked = 0
    rows_checked = 0

    for result_path in sorted(results_dir.glob('*/result.json')):
        data = json.loads(result_path.read_text(encoding='utf-8'))
        org_id = data.get('org_id')
        adapter = data.get('adapter')
        rows = data.get('rows') or []
        if not rows:
            continue
        orgs_checked += 1
        if adapter == 'cimb-leadership-v1':
            rows_checked += len(rows)
            try:
                manifest = Path(data['source_manifest']).resolve()
                if not manifest.is_relative_to((root / 'var/ingestion/runs').resolve()):
                    raise ValueError('structured manifest outside capture store')
                replay = build_result(manifest, org_id)
                if replay['rows'] != rows:
                    raise ValueError('structured rows disagree with raw source replay')
                status_counts['structured_replay_match'] += len(rows)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                status_counts['structured_replay_failed'] += len(rows)
                failures.append({'org_id': org_id, 'result': str(result_path),
                                 'status': 'structured_replay_failed', 'detail': str(exc)})
            continue
        for row in rows:
            rows_checked += 1
            if not row.get('evidence'):
                status_counts['missing_evidence'] += 1
                failures.append({'org_id': org_id, 'result': str(result_path),
                                 'name': row.get('source_display_name'), 'status': 'missing_evidence'})
                continue
            for evidence in iter_evidence(row):
                status, detail = validate_evidence_entry(root, evidence, cache)
                status_counts[status] += 1
                if status in ('hash_mismatch', 'offset_mismatch', 'quote_not_found', 'blob_missing'):
                    failures.append({'org_id': org_id, 'result': str(result_path),
                                      'name': row.get('source_display_name'), 'status': status, 'detail': detail})
                elif status == 'no_hash_or_quote' and adapter != 'cimb-leadership-v1':
                    # Only the CIMB structured-feed adapter is expected to produce blob-quote-free
                    # evidence (it cross-references raw/selected manifests instead - checked by
                    # deterministic.build_result, not here). Any other adapter landing here means a
                    # row silently lost its sha256/quote and this validator would otherwise pass it
                    # through uncounted - that is exactly the hard-requirement gap this script
                    # exists to close, so treat it as a failure rather than a silent pass.
                    failures.append({'org_id': org_id, 'result': str(result_path), 'adapter': adapter,
                                      'name': row.get('source_display_name'), 'status': status, 'detail': detail})

    return {
        'organisations_checked': orgs_checked,
        'rows_checked': rows_checked,
        'evidence_status_counts': dict(status_counts),
        'failure_count': len(failures),
        'failures': failures,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results-dir', type=Path, default=ROOT / 'var/ingestion/local_rosters')
    args = parser.parse_args()
    summary = run(args.results_dir, ROOT)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if summary['failures'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
