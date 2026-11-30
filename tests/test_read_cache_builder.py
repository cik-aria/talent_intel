"""Bounded, private read-cache staging tests; no canonical writes."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from talent_ingest.read_cache_builder import stage_core_collections, verify_staged_core


class PagedClient:
    def __init__(self, collections, *, ignore_fields=False, repeat_page=False,
                 pocketbase_empty_pages=False):
        self.collections = collections
        self.ignore_fields = ignore_fields
        self.repeat_page = repeat_page
        self.pocketbase_empty_pages = pocketbase_empty_pages
        self.calls = []

    def request(self, method, path):
        assert method == 'GET'
        url = urlsplit(path)
        name = url.path.split('/')[3]
        params = parse_qs(url.query)
        self.calls.append((name, params))
        rows = sorted(self.collections[name], key=lambda row: row['id'])
        page, size = int(params['page'][0]), int(params['perPage'][0])
        if self.repeat_page and page > 1:
            page = 1
        selected = rows[(page - 1) * size:page * size]
        if not self.ignore_fields:
            fields = set(params['fields'][0].split(','))
            selected = [{k: v for k, v in row.items() if k in fields} for row in selected]
        return {'items': selected, 'totalItems': len(rows),
                'totalPages': (len(rows) + size - 1) // size
                if self.pocketbase_empty_pages else max(1, (len(rows) + size - 1) // size)}


class ReadCacheBuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = {
            'organisations': [{'id': 'c1', 'name': 'Syarikat Satu', 'org_id': 'ORG1'}],
            'people': [{'id': f'p{i:03}', 'full_name': f'Nama {i}',
                        'legacy_payload': 'PRIVATE' * 1000} for i in range(25)],
            'person_history': [{'id': 'h1', 'person': 'p000', 'company': 'c1',
                                'role_title': 'Pengarah', 'start_year': 2020}],
        }

    def test_field_projected_pages_and_bounded_shards_without_publication(self):
        client = PagedClient(self.rows)
        result = stage_core_collections(self.root, client, page_size=7,
                                        max_shard_bytes=480, max_row_bytes=250)
        self.assertEqual(result['counts'], {'organisations': 1, 'people': 25, 'person_history': 1})
        self.assertFalse((self.root / 'latest.json').exists())
        self.assertTrue(all(int(args['perPage'][0]) == 7 and args['sort'] == ['id']
                            and 'fields' in args for _, args in client.calls))
        files = list(result['path'].rglob('*.jsonl'))
        self.assertGreater(len(files), 3)
        for relative, metadata in result['files'].items():
            raw = (result['path'] / relative).read_bytes()
            self.assertLessEqual(len(raw), 480)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), metadata['sha256'])
            self.assertEqual(len(raw), metadata['bytes'])
            self.assertNotIn(b'PRIVATE', raw)
        people = [json.loads(line) for file in files if file.parent.name == 'people'
                  for line in file.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(people), 25)
        self.assertEqual(people[0]['id'], 'p000')

    def test_oversize_row_and_ignored_field_projection_fail_without_pointer(self):
        small_extra = {**self.rows, 'people': [
            {'id': 'p1', 'full_name': 'Nama', 'legacy_payload': 'PRIVATE'}]}
        for client, pattern in [(PagedClient(small_extra, ignore_fields=True), 'unexpected fields'),
                                (PagedClient({**self.rows, 'people': [
                                    {'id': 'p1', 'full_name': 'X' * 900}]}), 'row exceeds')]:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                stage_core_collections(self.root, client, page_size=3,
                                       max_shard_bytes=480, max_row_bytes=250)
            self.assertFalse((self.root / 'latest.json').exists())

    def test_disposable_pocketbase_projects_fields_before_transport(self):
        import os
        from relational_fixture import Fixture
        from talent_ingest.relational_schema import migrate
        from talent_ingest.source_registry import path_for
        binary = os.getenv('TALENT_RELATIONAL_PB_BINARY')
        if not binary or not Path(binary).is_file():
            self.skipTest('disposable PocketBase 0.22.14 binary unavailable')
        pb = Fixture()
        self.addCleanup(pb.close)
        people, companies = pb.seed([
            {'name': 'full_name', 'type': 'text'},
            {'name': 'roles', 'type': 'json', 'options': {'maxSize': 1000000}},
        ], [{'full_name': 'Jane Tan', 'roles': []}])
        migrate(pb.client, dry_run=False)
        pb.client.request('POST', path_for('entity_write_state'),
                          {'id': 'v2state00000001', 'mode': 'legacy', 'generation': 0})
        empty = stage_core_collections(self.root, pb.client, page_size=1,
                                       max_shard_bytes=2048, max_row_bytes=1024)
        self.assertEqual(verify_staged_core(self.root, empty['path'])['counts']
                         ['person_history'], 0)
        pb.client.request('POST', path_for('person_history'), {
            'person': people[0]['id'], 'company': companies[0]['id'],
            'role_title': 'Director', 'appointment_status': 'current',
            'legacy_payload': {'private': 'HIDDEN'},
        })
        result = stage_core_collections(self.root, pb.client, page_size=1,
                                        max_shard_bytes=2048, max_row_bytes=1024)
        self.assertEqual(result['counts'], {'organisations': 1, 'people': 1, 'person_history': 1})
        for path in result['files']:
            self.assertNotIn(b'HIDDEN', (result['path'] / path).read_bytes())
        self.assertFalse((self.root / 'latest.json').exists())

    def test_empty_collection_with_zero_pages_verifies_without_a_shard(self):
        rows = {**self.rows, 'person_history': []}
        result = stage_core_collections(self.root,
                                        PagedClient(rows, pocketbase_empty_pages=True))
        verified = verify_staged_core(self.root, result['path'])
        self.assertEqual(verified['counts']['person_history'], 0)
        self.assertFalse(any(path.startswith('person_history/')
                             for path in result['files']))
        self.assertFalse((self.root / 'latest.json').exists())

    def test_background_default_uses_bounded_hundred_row_pages(self):
        client = PagedClient(self.rows)
        stage_core_collections(self.root, client)
        self.assertTrue(all(args['perPage'] == ['100'] for _, args in client.calls))

    def test_staging_symlink_cannot_escape_private_root(self):
        import os
        outside = self.root.parent / (self.root.name + '-outside')
        outside.mkdir()
        try:
            os.symlink(outside, self.root / 'staging', target_is_directory=True)
        except OSError as exc:
            self.skipTest('directory symlinks unavailable: ' + str(exc))
        with self.assertRaisesRegex(ValueError, 'escapes private cache'):
            stage_core_collections(self.root, PagedClient(self.rows))
        self.assertEqual(list(outside.iterdir()), [])

    def test_staged_manifest_verifies_hashes_rows_and_links_without_publication(self):
        from talent_ingest.read_cache_builder import verify_staged_core
        result = stage_core_collections(self.root, PagedClient(self.rows), page_size=7,
                                        max_shard_bytes=480, max_row_bytes=250)
        verified = verify_staged_core(self.root, result['path'], max_shard_bytes=480)
        self.assertEqual(verified['status'], 'verified_unpublished')
        self.assertEqual(verified['counts'], result['counts'])
        self.assertFalse((self.root / 'latest.json').exists())

    def test_changed_or_missing_shard_fails_verification(self):
        from talent_ingest.read_cache_builder import verify_staged_core
        for change, pattern in [('tamper', 'checksum'), ('missing', 'missing shard')]:
            with self.subTest(change=change):
                result = stage_core_collections(self.root, PagedClient(self.rows), page_size=7,
                                                max_shard_bytes=480, max_row_bytes=250)
                target = result['path'] / next(iter(result['files']))
                if change == 'tamper':
                    target.write_bytes(target.read_bytes() + b'X')
                else:
                    target.unlink()
                with self.assertRaisesRegex(ValueError, pattern):
                    verify_staged_core(self.root, result['path'], max_shard_bytes=480)
                self.assertFalse((self.root / 'latest.json').exists())

    def test_unlisted_stage_file_is_rejected(self):
        from talent_ingest.read_cache_builder import verify_staged_core
        result = stage_core_collections(self.root, PagedClient(self.rows), page_size=7,
                                        max_shard_bytes=480, max_row_bytes=250)
        (result['path'] / 'unlisted.jsonl').write_text('{"id":"extra"}\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'unexpected staged file'):
            verify_staged_core(self.root, result['path'], max_shard_bytes=480)
        self.assertFalse((self.root / 'latest.json').exists())

    def test_missing_person_link_and_forged_extra_field_fail(self):
        from talent_ingest.read_cache_builder import verify_staged_core
        broken = {**self.rows, 'person_history': [
            {**self.rows['person_history'][0], 'person': 'absent'}]}
        result = stage_core_collections(self.root, PagedClient(broken), page_size=7,
                                        max_shard_bytes=480, max_row_bytes=250)
        with self.assertRaisesRegex(ValueError, 'dangling person'):
            verify_staged_core(self.root, result['path'], max_shard_bytes=480)
        result = stage_core_collections(self.root, PagedClient(self.rows), page_size=7,
                                        max_shard_bytes=1024, max_row_bytes=250)
        relative = next(k for k in result['files'] if k.startswith('people/'))
        path = result['path'] / relative
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        rows[0]['legacy_payload'] = 'PRIVATE'
        raw = b''.join((json.dumps(row, ensure_ascii=False, sort_keys=True,
                                   separators=(',', ':')) + '\n').encode() for row in rows)
        path.write_bytes(raw)
        manifest_path = result['path'] / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files'][relative]['sha256'] = hashlib.sha256(raw).hexdigest()
        manifest['files'][relative]['bytes'] = len(raw)
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'unexpected fields'):
            verify_staged_core(self.root, result['path'], max_shard_bytes=1024)
        self.assertFalse((self.root / 'latest.json').exists())

    def test_duplicate_page_is_rejected(self):
        client = PagedClient(self.rows, repeat_page=True)
        with self.assertRaisesRegex(ValueError, 'non-monotonic'):
            stage_core_collections(self.root, client, page_size=7)
        self.assertFalse((self.root / 'latest.json').exists())


if __name__ == '__main__':
    unittest.main()
