"""Reverify and evaluate enrichment facts before loading; flagged facts remain held.

Usage: python scripts/jev_score.py <batch.verified.jsonl> [--bursa-store <capture-store>]
The verification file is refreshed with content-bound receipts. Old index-only scores
cannot authorise a load. Corrected facts get new evaluations; identical scores, including
flags, are reused. No PocketBase writes occur here.
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from talent_ingest.jev import Evaluator, URL, QUESTION, claim_of  # compatibility for audit tools
from scripts import verify_enrichment as ve


def score_file(path, key, sources):
    path = Path(path)
    if not path.name.endswith('.verified.jsonl'):
        raise ValueError('expected a .verified.jsonl file')
    original = path.with_name(path.name.replace('.verified.jsonl', '.jsonl'))
    rows = None
    if not original.exists():
        # Recheck the source rules even when only the checked envelope remains.
        rows = []
        for raw in path.read_text(encoding='utf-8').splitlines():
            if not raw.strip(): continue
            row = json.loads(raw)
            facts = {}
            for check in row['checks']:
                facts.setdefault(check['field'], []).append(check['fact'])
            rows.append({k: v for k, v in row.items() if k != 'checks'} | {'facts': facts})
    totals, _, target = ve.verify(original, sources,
        Evaluator(key=key, cache_dir=path.parent / '.jev_cache'), rows=rows)
    scores = []
    for raw in target.read_text(encoding='utf-8').splitlines():
        if not raw.strip(): continue
        person = json.loads(raw)
        for index, check in enumerate(person['checks']):
            receipt = check.get('verification') or {}
            scores.append({'person_id': person['person_id'], 'index': index,
                           'field': check['field'], 'jev': receipt.get('score'),
                           'input_sha256': receipt.get('input_sha256'), 'verification': receipt})
    jpath = path.with_name(path.name.replace('.verified.jsonl', '.jev.jsonl'))
    jpath.write_text(''.join(json.dumps(row, ensure_ascii=False)+'\n' for row in scores), encoding='utf-8')
    print(f"{path.name}: {totals['verified']}/{totals['facts']} passed rules and Jev; others held for review")
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('files', nargs='+', type=Path)
    parser.add_argument('--bursa-store', type=Path)
    args = parser.parse_args(argv)
    sources = ve.Sources(bursa_store=args.bursa_store)
    for path in args.files:
        score_file(path, os.environ.get('TYPESAFE_API_KEY', ''), sources)


if __name__ == '__main__':
    main()
