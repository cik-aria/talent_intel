"""Offline deterministic source extraction. No network or model dependencies."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4
from .artifacts import atomic_json, load_snapshot, utc_now
from .cimb import PAGE, discover_endpoint, select_rows


def build_result(manifest, org_id):
    if org_id == 'ORG00300':
        from .certified_bnm import build_result as build_bnm
        return build_bnm(manifest, org_id)
    bundle = load_snapshot(manifest)
    if org_id != 'ORG00417' or bundle['org_id'] != org_id:
        raise ValueError('unsupported adapter or source organisation mismatch')
    if len(bundle['pages']) != 2:
        raise ValueError('structured extraction requires exactly two selected sections')
    documents = [json.loads(page['content']) for page in bundle['pages']]
    if any(not isinstance(doc, dict) or doc.get('adapter') != 'cimb-leadership-v1'
           or doc.get('org_id') != org_id for doc in documents):
        raise ValueError('invalid structured source schema or organisation')
    if {doc.get('section') for doc in documents} != {'board', 'management'}:
        raise ValueError('missing or duplicate structured section')
    raw_paths = {doc.get('raw_manifest') for doc in documents}
    if len(raw_paths) != 1 or not isinstance(next(iter(raw_paths)), str):
        raise ValueError('inconsistent raw manifest references')
    raw_path = Path(next(iter(raw_paths))).resolve()
    if raw_path.name != 'manifest.json' or raw_path.parent.parent.name != 'runs':
        raise ValueError('invalid raw manifest location')
    if raw_path.parents[2] != Path(manifest).resolve().parents[2]:
        raise ValueError('raw evidence must be in the same snapshot store')
    raw = load_snapshot(raw_path)
    if raw['org_id'] != org_id or raw['company'] != bundle['company'] or len(raw['pages']) != 2:
        raise ValueError('raw source identity or page count mismatch')
    html_pages = [p for p in raw['pages'] if p['url'] == PAGE]
    if len(html_pages) != 1:
        raise ValueError('raw leadership HTML missing')
    endpoint = discover_endpoint(html_pages[0]['content'])
    feed_pages = [p for p in raw['pages'] if p['url'] == endpoint]
    if len(feed_pages) != 1:
        raise ValueError('raw declared feed missing')
    feed = feed_pages[0]
    expected = select_rows(json.loads(feed['content']))
    output = []
    for section in ('board', 'management'):
        index = next(i for i, d in enumerate(documents) if d['section'] == section)
        doc, page = documents[index], bundle['pages'][index]
        rows = [r for r in expected if r['section'] == section]
        if (doc.get('source_url') != endpoint or page['url'] != endpoint + '#' + section
                or page['fetched_at'] != feed['fetched_at'] or doc.get('rows') != rows):
            raise ValueError('selected rows or metadata disagree with raw evidence: ' + section)
        for row in rows:
            output.append({'source_display_name': row['full_name'], 'source_position': row['position'],
                           'section': section, 'source_profile_url': row['profile_url'],
                           'identity_status': 'unresolved',
                           'evidence': {'source_url': endpoint, 'observed_at': feed['fetched_at'],
                                        'raw_manifest': str(raw_path), 'raw_sha256': feed['sha256'],
                                        'selected_manifest': str(Path(manifest).resolve()),
                                        'selected_sha256': page['sha256']}})
    canonical = json.dumps(expected, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return {'schema_version': 1, 'method': 'deterministic', 'adapter': 'cimb-leadership-v1',
            'status': 'source_extracted', 'review_status': 'required', 'org_id': org_id,
            'company': bundle['company'], 'observed_at': feed['fetched_at'],
            'source_manifest': str(Path(manifest).resolve()),
            'content_fingerprint': hashlib.sha256(canonical).hexdigest(),
            'counts': {section + '_section_rows': sum(r['section'] == section for r in output)
                       for section in ('board', 'management')},
            'rows': output, 'extraction_cost_usd': 0, 'provider_calls': 0,
            'checks': {'source_fidelity': 'passed', 'identity_resolution': 'pending',
                       'status_news_review': 'pending', 'database_update': 'not_applied'}}


def extract(manifest, org_id, *, dry_run=False):
    path = Path(manifest).resolve()
    if path.name != 'manifest.json' or path.parent.parent.name != 'runs':
        raise ValueError('invalid manifest location')
    if dry_run:
        return {**build_result(path, org_id), 'mode': 'dry_run'}
    attempt_id = uuid4().hex
    attempt_path = path.parents[2] / 'extractions' / attempt_id / 'attempt.json'
    attempt = {'attempt_id': attempt_id, 'org_id': org_id, 'source_manifest': str(path),
               'status': 'started', 'started_at': utc_now(), 'method': 'deterministic'}
    atomic_json(attempt_path, attempt)
    try:
        result = build_result(path, org_id)
        result['attempt_path'] = str(attempt_path)
        result['mode'] = 'extract'
        attempt.update(status='completed', completed_at=utc_now(), result=result)
        atomic_json(attempt_path, attempt)
        return result
    except Exception as exc:
        attempt.update(status='failed', completed_at=utc_now(), error=str(exc))
        atomic_json(attempt_path, attempt)
        raise ValueError(f'deterministic extraction failed; attempt: {attempt_path}: {exc}') from exc
