"""Shadow-only source eligibility. Trusted adapters replay claims; flags are not proof."""
import hashlib
import json
import math
import re
from pathlib import Path
from talent_ingest.artifacts import load_snapshot, parse_timestamp, validate_url, check_source_content

TARGETS = {'person': 'people', 'company': 'organisations', 'history': 'person_history',
           'risk': 'risk_records', 'membership': 'coverage_memberships'}
CONFIG = ('company', 'url', 'purpose', 'allowed_facts', 'adapter_version', 'authority_class', 'replaces', 'discovery_scope')
# A page's explicit manifest 'format' (see artifacts.CONTENT_FORMATS) maps to the immutable
# media_type stamped on its `sources` record. A page with no 'format' key - every capture taken
# before this field existed, and any caller that still doesn't pass one - keeps the original
# hardcoded 'text/markdown' label so already-imported evidence never appears to change on replay.
MEDIA_TYPES = {'markdown': 'text/markdown', 'html': 'text/html'}


def canonical_value(value):
    """Stable JSON numbers across Python/Go; reject values unsafe in PB's JS runtime."""
    if isinstance(value, bool) or value is None or isinstance(value, str): return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or abs(value) > 9007199254740991:
            raise ValueError('numeric value cannot round-trip safely; preserve as source text')
        return int(value) if int(value) == value else value
    if isinstance(value, list): return [canonical_value(v) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: canonical_value(v) for k, v in value.items()}
    raise ValueError('unsupported JSON value')


def target_context(row):
    return fingerprint({k: row.get(k, '') for k in ('id', 'person', 'company')})


def fingerprint(value):
    value = canonical_value(value)
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def path_for(collection, record_id=None):
    if record_id is not None and not re.fullmatch('[a-z0-9]{15}', record_id):
        raise ValueError('invalid record id')
    return '/api/collections/' + collection + '/records' + ('/' + record_id if record_id else '')


def prepare_capture_registration(root, endpoint, company, manifest_path, *, now):
    """Verify immutable local capture bytes and derive a PB source row without writing it.

    The future production caller must still register this row through a scoped PB
    transaction; this function never marks the endpoint usable or certifies facts.
    """
    root = Path(root).resolve()
    path = Path(manifest_path).resolve()
    if not path.is_relative_to(root) or len(path.parents) < 3 or path.parents[2] != root:
        raise ValueError('manifest outside configured capture root')
    if endpoint.get('company') != company.get('id'):
        raise ValueError('endpoint company mismatch')
    bundle = load_snapshot(path, now=now)
    if bundle['org_id'] != company.get('org_id'):
        raise ValueError('capture company mismatch')
    for page in bundle['pages']:
        if parse_timestamp(page['fetched_at']) > now:
            raise ValueError('future capture')
        check_source_content(page['content'])
    pages = [page for page in bundle['pages'] if page['url'] == endpoint['url']]
    if len(pages) != 1:
        raise ValueError('registered URL missing or duplicated')
    page = pages[0]
    key = fingerprint([endpoint['id'], bundle['run_id'], page['url'],
                       page['sha256'], page['fetched_at']])
    record = dict(
        id=key[:15], capture_key=key, registry=endpoint['id'],
        source_kind='web_capture', url_raw=page['url'], url_canonical=page['url'],
        content_sha256=page['sha256'],
        artifact_key='blobs/' + page['sha256'] + '/document.md',
        manifest_key=path.relative_to(root).as_posix(),
        registry_fingerprint=fingerprint({k: endpoint.get(k, '') for k in CONFIG}),
        fetched_at=parse_timestamp(page['fetched_at']).isoformat(timespec='milliseconds'),
        capture_status='fetched',
        media_type=MEDIA_TYPES.get(page.get('format'), 'text/markdown'),
    )
    return record, page['content']


class SourceRegistry:
    def __init__(self, client, artifacts_root, *, certifiers=None):
        client.assert_sandbox()
        self.client, self.root = client, Path(artifacts_root).resolve()
        self.certifiers = dict(certifiers or {})

    def get(self, collection, record_id):
        return self.client.request('GET', path_for(collection, record_id))

    def put_immutable(self, collection, body):
        existing = self.client.request('GET', path_for(collection, body['id']), allow_missing=True)
        if existing is not None:
            for key, value in body.items():
                actual = existing.get(key)
                if (key.endswith('_at') or key == 'valid_until') and value and actual:
                    if parse_timestamp(value) == parse_timestamp(actual):
                        continue
                if fingerprint(actual) != fingerprint(value):
                    raise ValueError('immutable record mismatch: ' + collection + '.' + key)
            return existing
        return self.client.request('POST', path_for(collection), body)

    def register_endpoint(self, *, company, url, purpose, allowed_facts, adapter_version,
                          authority_class='primary', replaces='', discovery_scope=''):
        self.get('organisations', company)
        validate_url(url)
        if authority_class not in ('primary', 'secondary') or not purpose or not adapter_version:
            raise ValueError('endpoint policy missing')
        if not isinstance(allowed_facts, list) or not allowed_facts or any(not isinstance(x, str) or not re.fullmatch('[a-z][a-z0-9_]*', x) for x in allowed_facts):
            raise ValueError('explicit field allowlist required')
        if replaces and self.get('source_registry', replaces)['company'] != company:
            raise ValueError('replacement belongs to different company')
        config = dict(company=company, url=url, purpose=purpose, allowed_facts=sorted(set(allowed_facts)),
                      adapter_version=adapter_version, authority_class=authority_class, replaces=replaces, discovery_scope=discovery_scope)
        key = fingerprint(config)
        prior = self.client.request('GET', path_for('source_registry', key[:15]), allow_missing=True)
        if prior:
            if self.config_hash(prior) != key: raise ValueError('registry configuration changed')
            return prior
        return self.put_immutable('source_registry', dict(config, id=key[:15], registry_key=key, usability='pending_verification'))

    @staticmethod
    def config_hash(endpoint):
        return fingerprint({k: endpoint.get(k, '') for k in CONFIG})

    def set_usability(self, endpoint_id, state, reason):
        if state not in ('pending_verification', 'usable', 'needs_repair', 'unsuitable'):
            raise ValueError('invalid usability')
        if state in ('needs_repair', 'unsuitable') and not reason.strip():
            raise ValueError('failure reason required')
        return self.client.request('PATCH', path_for('source_registry', endpoint_id), {'usability': state, 'reason': reason})

    def _capture(self, endpoint, manifest_path, now):
        company = self.get('organisations', endpoint['company'])
        return prepare_capture_registration(self.root, endpoint, company,
                                            manifest_path, now=now)

    def import_capture(self, endpoint_id, manifest_path, *, now):
        record, _ = self._capture(self.get('source_registry', endpoint_id), manifest_path, now)
        return self.put_immutable('sources', record)

    def _validate(self, source_id, claim, now):
        source = self.get('sources', source_id)
        if source.get('source_kind') != 'web_capture': raise ValueError('legacy import cannot certify freshness')
        endpoint = self.get('source_registry', source['registry'])
        if endpoint.get('usability') in ('needs_repair', 'unsuitable'): raise ValueError('source unusable')
        reconstructed, content = self._capture(endpoint, self.root / source['manifest_key'], now)
        # Compare the full immutable metadata, including original observation time.
        for key, value in reconstructed.items():
            actual = source.get(key)
            if key == 'fetched_at' and actual and parse_timestamp(actual) == parse_timestamp(value): continue
            if actual != value: raise ValueError('source binding changed: ' + key)
        required = {'target', 'field_path', 'value', 'quote', 'quote_start', 'quote_end', 'fact_kind'}
        if set(claim) != required: raise ValueError('invalid claim shape')
        target = claim['target']
        if not isinstance(target, dict) or len(target) != 1 or not set(target) <= TARGETS.keys():
            raise ValueError('exactly one supported target required')
        kind, target_id = next(iter(target.items()))
        row = self.get(TARGETS[kind], target_id)
        if kind == 'company' and target_id != endpoint['company']: raise ValueError('wrong company')
        if kind in ('history', 'membership', 'risk') and row.get('company') != endpoint['company']:
            raise ValueError('target company mismatch')
        field = claim['field_path']
        if field not in endpoint['allowed_facts'] or field not in row or field in ('id', 'revision', 'is_manually_edited'):
            raise ValueError('field outside certified scope')
        if claim['fact_kind'] not in ('current', 'historical'): raise ValueError('invalid fact kind')
        if claim['fact_kind'] == 'current' and (endpoint['authority_class'] != 'primary' or endpoint['purpose'] == 'annual_report'):
            raise ValueError('source cannot establish current fact')
        start, end, quote = claim['quote_start'], claim['quote_end'], claim['quote']
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content) or not quote or content[start:end] != quote:
            raise ValueError('quote offsets mismatch')
        adapter = self.certifiers.get(endpoint['adapter_version'])
        if adapter is None or adapter(endpoint, {**source, 'target_record': row}, content, claim) is not True:
            raise ValueError('source-specific entity/section/fact certification failed')
        return source, endpoint, row

    def certify(self, source_id, claim, *, now):
        source, endpoint, row = self._validate(source_id, claim, now)
        context = target_context(row)
        key = fingerprint([source_id, claim, endpoint['adapter_version'], context])
        return self.put_immutable('record_evidence', dict(id=key[:15], source=source_id, **claim['target'],
            field_path=claim['field_path'], raw_value=claim['value'], quote=claim['quote'],
            quote_start=claim['quote_start'], quote_end=claim['quote_end'], fact_kind=claim['fact_kind'],
            extraction_method='source_adapter_replay', extraction_version=endpoint['adapter_version'],
            dedup_key=key, target_context_fingerprint=context, claim_status='supports', observed_at=source['fetched_at']))

    def replay_evidence(self, evidence_id, *, now):
        evidence = self.get('record_evidence', evidence_id)
        if evidence.get('alias') or evidence.get('claim_status') != 'supports': raise ValueError('evidence is not supporting')
        claim = dict(target={k: evidence[k] for k in TARGETS if evidence.get(k)},
                     field_path=evidence['field_path'], value=evidence['raw_value'], quote=evidence['quote'],
                     quote_start=evidence['quote_start'], quote_end=evidence['quote_end'], fact_kind=evidence['fact_kind'])
        source, endpoint, row = self._validate(evidence['source'], claim, now)
        context = target_context(row)
        key = fingerprint([source['id'], claim, endpoint['adapter_version'], context])
        if (evidence.get('target_context_fingerprint') != context or evidence['id'] != key[:15] or evidence['dedup_key'] != key or
            evidence['extraction_method'] != 'source_adapter_replay' or evidence['extraction_version'] != endpoint['adapter_version'] or
            parse_timestamp(evidence['observed_at']) != parse_timestamp(source['fetched_at'])):
            raise ValueError('evidence binding changed')
        return {'claim': claim, 'source': source, 'target_record': row, 'evidence': evidence}
