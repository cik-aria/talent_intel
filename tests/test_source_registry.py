import copy
from datetime import datetime, timezone, timedelta
import importlib.util
from pathlib import Path
import tempfile
import unittest

from talent_ingest.artifacts import save_snapshot

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
CONTENT = 'Example Company\nBoard members\nJane Tan — Chairperson\n'


class MemoryClient:
    def __init__(self):
        self.tables = {'organisations': {'org000000000001': {'id': 'org000000000001', 'org_id': 'ORG1', 'name': 'Example Company'}},
                       'people': {'person000000001': {'id': 'person000000001', 'full_name': 'Jane Tan'}},
                       'person_history': {'history00000001': {'id': 'history00000001', 'company': 'org000000000001', 'person': 'person000000001', 'role_title': 'Chairperson'}}}
    def assert_sandbox(self): pass
    def request(self, method, path, body=None, allow_missing=False):
        bits = path.split('/'); collection = bits[3]; record_id = bits[5] if len(bits) > 5 else None
        table = self.tables.setdefault(collection, {})
        if method == 'GET':
            if record_id not in table and not allow_missing: raise ValueError('missing record')
            return copy.deepcopy(table.get(record_id))
        if method == 'POST':
            if body['id'] in table: raise ValueError('duplicate record')
            table[body['id']] = copy.deepcopy(body)
            return copy.deepcopy(body)
        if method == 'PATCH':
            table[record_id].update(copy.deepcopy(body)); return copy.deepcopy(table[record_id])
        raise AssertionError(method)


def certifier(endpoint, capture, content, claim):
    # Synthetic source-specific replay, NOT an adapter enabled for real organisations.
    return (endpoint['company'] == 'org000000000001' and
            content.startswith('Example Company\nBoard members\n') and
            claim['target'] == {'history': 'history00000001'} and
            claim['field_path'] == 'role_title' and claim['value'] == 'Chairperson' and
            claim['quote'] == 'Jane Tan — Chairperson' and claim['fact_kind'] == 'current')


class SourceRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.client = MemoryClient()

    def service(self):
        path = ROOT / 'talent_ingest/source_registry.py'
        self.assertTrue(path.exists(), 'Source registry service is not implemented')
        spec = importlib.util.spec_from_file_location('source_registry', path)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module.SourceRegistry(self.client, self.root, certifiers={'synthetic:v1': certifier})

    def endpoint(self, service, **kwargs):
        return service.register_endpoint(company='org000000000001', url='https://example.org/board',
                                         purpose=kwargs.pop('purpose', 'board'), allowed_facts=['role_title'],
                                         adapter_version=kwargs.pop('adapter_version', 'synthetic:v1'), **kwargs)

    def capture(self, service, endpoint, observed=NOW, content=CONTENT, failures=None, org='ORG1', url='https://example.org/board', format=None):
        page = {'url': url, 'content': content, 'fetched_at': observed.isoformat()}
        if format is not None:
            page['format'] = format
        manifest = save_snapshot(self.root, company='Example Company', org_id=org, website='https://example.org',
                                 pages=[page], failures=failures or [])
        return service.import_capture(endpoint['id'], manifest, now=NOW)

    def claim(self):
        quote = 'Jane Tan — Chairperson'; start = CONTENT.index(quote)
        return {'target': {'history': 'history00000001'}, 'field_path': 'role_title', 'value': 'Chairperson',
                'quote': quote, 'quote_start': start, 'quote_end': start + len(quote), 'fact_kind': 'current'}

    def test_registration_and_import_are_idempotent(self):
        service = self.service(); endpoint = self.endpoint(service)
        self.assertEqual(endpoint, self.endpoint(service))
        capture = self.capture(service, endpoint)
        again = service.import_capture(endpoint['id'], self.root / capture['manifest_key'], now=NOW)
        self.assertEqual(capture, again)
        self.assertEqual(len(self.client.tables['sources']), 1)

    def test_unchanged_live_content_gets_new_observation_not_new_blob(self):
        service = self.service(); endpoint = self.endpoint(service)
        first = self.capture(service, endpoint, NOW - timedelta(hours=2))
        second = self.capture(service, endpoint)
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(first['artifact_key'], second['artifact_key'])
        self.assertNotEqual(first['fetched_at'], second['fetched_at'])

    def test_failed_partial_wrong_entity_wrong_url_future_and_old_capture_rejected(self):
        service = self.service(); endpoint = self.endpoint(service)
        cases = [dict(failures=['failed page']), dict(org='WRONG'), dict(url='https://example.org/subsidiary'),
                 dict(observed=NOW+timedelta(seconds=1)), dict(observed=NOW-timedelta(hours=25)),
                 dict(content='# Page Not Found')]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError): self.capture(service, endpoint, **args)
        self.assertFalse(self.client.tables.get('sources'))

    def test_claim_replayed_against_exact_offsets_and_scope(self):
        service = self.service(); endpoint = self.endpoint(service); capture = self.capture(service, endpoint)
        claim = self.claim(); evidence = service.certify(capture['id'], claim, now=NOW)
        self.assertEqual(service.replay_evidence(evidence['id'], now=NOW)['claim'], claim)
        for update in [{'quote_start': True}, {'quote_end': 999}, {'value': 'CEO'}, {'target': {'history':'history00000001', 'person':'person000000001'}}]:
            with self.subTest(update=update), self.assertRaises(ValueError):
                service.certify(capture['id'], {**claim, **update}, now=NOW)

    def test_pending_flags_or_unknown_adapter_cannot_certify_scope(self):
        service = self.service(); endpoint = self.endpoint(service, adapter_version='unsupported')
        capture = self.capture(service, endpoint)
        service.set_usability(endpoint['id'], 'usable', 'declared usable')
        with self.assertRaises(ValueError): service.certify(capture['id'], self.claim(), now=NOW)

    def test_annual_report_and_secondary_source_cannot_establish_current_role(self):
        service = self.service()
        for options in [dict(purpose='annual_report'), dict(authority_class='secondary')]:
            endpoint = self.endpoint(service, **options)
            capture = self.capture(service, endpoint)
            with self.assertRaises(ValueError): service.certify(capture['id'], self.claim(), now=NOW)

    def test_blob_tampering_and_changed_registry_invalidate_replay(self):
        service = self.service(); endpoint = self.endpoint(service); capture = self.capture(service, endpoint)
        evidence = service.certify(capture['id'], self.claim(), now=NOW)
        self.client.tables['source_registry'][endpoint['id']]['allowed_facts'] = []
        with self.assertRaises(ValueError): service.replay_evidence(evidence['id'], now=NOW)
        self.client.tables['source_registry'][endpoint['id']]['allowed_facts'] = ['role_title']
        (self.root / capture['artifact_key']).write_text('changed')
        with self.assertRaises(ValueError): service.replay_evidence(evidence['id'], now=NOW)

    def test_nested_capture_root_and_reassigned_history_rejected(self):
        service = self.service(); endpoint = self.endpoint(service)
        nested = save_snapshot(self.root / 'nested', company='Example Company', org_id='ORG1', website='https://example.org',
            pages=[{'url':endpoint['url'], 'content':CONTENT, 'fetched_at':NOW.isoformat()}], failures=[])
        with self.assertRaises(ValueError): service.import_capture(endpoint['id'],nested,now=NOW)
        capture = self.capture(service,endpoint)
        evidence = service.certify(capture['id'],self.claim(),now=NOW)
        self.client.tables['person_history']['history00000001']['person'] = 'other0000000001'
        with self.assertRaises(ValueError): service.replay_evidence(evidence['id'],now=NOW)

    def test_replacement_preserves_old_endpoint_and_failure_has_reason(self):
        service = self.service(); old = self.endpoint(service)
        new = service.register_endpoint(company=old['company'], url='https://example.org/new-board', purpose='board',
                                        allowed_facts=['role_title'], adapter_version='synthetic:v1', replaces=old['id'])
        self.assertEqual(new['replaces'], old['id']); self.assertNotEqual(new['id'], old['id'])
        service.set_usability(old['id'], 'needs_repair', 'HTTP 404')
        self.assertEqual(self.client.tables['source_registry'][old['id']]['reason'], 'HTTP 404')
        with self.assertRaises(ValueError): service.set_usability(old['id'], 'unsuitable', '')

    def test_explicit_html_format_is_labeled_and_legacy_omission_stays_markdown(self):
        service = self.service(); endpoint = self.endpoint(service)
        html = '<html><body><h1>Example Company</h1><p>Jane Tan — Chairperson</p></body></html>'
        html_capture = self.capture(service, endpoint, content=html, format='html')
        self.assertEqual(html_capture['media_type'], 'text/html')
        legacy_capture = self.capture(service, endpoint, observed=NOW - timedelta(hours=1), format=None)
        self.assertEqual(legacy_capture['media_type'], 'text/markdown')
        with self.assertRaises(ValueError):
            self.capture(service, endpoint, observed=NOW - timedelta(hours=2), format='pdf')

    def test_legacy_manifest_without_format_field_replays_unchanged(self):
        # Simulates immutable evidence captured before the format field existed: the manifest
        # file on disk has no 'format' key at all, not even an explicit default. Recapturing
        # against the same file must reproduce the exact stored media_type, or replay_evidence's
        # immutable-record comparison would reject already-certified evidence as "changed".
        service = self.service(); endpoint = self.endpoint(service)
        manifest = save_snapshot(self.root, company='Example Company', org_id='ORG1', website='https://example.org',
                                 pages=[{'url': endpoint['url'], 'content': CONTENT, 'fetched_at': NOW.isoformat()}], failures=[])
        raw = manifest.read_text(encoding='utf-8')
        self.assertNotIn('"format"', raw, 'helper must not inject a default format into the manifest')
        first = service.import_capture(endpoint['id'], manifest, now=NOW)
        self.assertEqual(first['media_type'], 'text/markdown')
        again = service.import_capture(endpoint['id'], manifest, now=NOW)
        self.assertEqual(first, again)


if __name__ == '__main__': unittest.main()
