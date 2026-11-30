"""Frozen-state consistency checks for private, unpublished cache staging."""
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from talent_ingest.read_cache_consistency import stage_verified_core


class FrozenClient:
    def __init__(self, *, states=None, mutate_on_page=None):
        self.rows = {
            'organisations': [{'id': 'c1', 'name': 'Syarikat Satu'}],
            'people': [{'id': 'p1', 'full_name': 'Nama Satu'},
                       {'id': 'p2', 'full_name': 'Nama Dua'}],
            'person_history': [{'id': 'h1', 'person': 'p1', 'company': 'c1'}],
        }
        self.states = states or [self.state()]
        self.mutate_on_page = mutate_on_page
        self.state_reads = 0
        self.page_reads = 0

    @staticmethod
    def state(**changes):
        return {'id': 'v2state00000001', 'mode': 'frozen',
                'generation': 4, 'read_epoch': 12, **changes}

    def request(self, method, path):
        assert method == 'GET'
        if path == '/api/collections/entity_write_state/records/v2state00000001':
            index = min(self.state_reads, len(self.states) - 1)
            self.state_reads += 1
            state = self.states[index]
            if isinstance(state, Exception):
                raise state
            return state
        url = urlsplit(path)
        name = url.path.split('/')[3]
        params = parse_qs(url.query)
        self.page_reads += 1
        if self.mutate_on_page and self.page_reads == self.mutate_on_page:
            self.rows['people'][0]['full_name'] = 'Nama Berubah'
        rows = sorted(self.rows[name], key=lambda row: row['id'])
        page, size = int(params['page'][0]), int(params['perPage'][0])
        fields = set(params['fields'][0].split(','))
        return {'items': [{key: value for key, value in row.items() if key in fields}
                          for row in rows[(page - 1) * size:page * size]],
                'totalItems': len(rows),
                'totalPages': max(1, (len(rows) + size - 1) // size)}


class ReadCacheConsistencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_frozen_state_bounds_verified_unpublished_stage(self):
        client = FrozenClient()
        result = stage_verified_core(self.root, client, page_size=1)
        self.assertEqual(result['status'], 'verified_unpublished')
        self.assertEqual(result['source_state'],
                         {'mode': 'frozen', 'generation': 4, 'read_epoch': 12})
        self.assertEqual(result['counts']['people'], 2)
        self.assertEqual(client.state_reads, 2)
        self.assertTrue(result['path'].is_dir())
        self.assertFalse((self.root / 'latest.json').exists())

    def test_epoch_race_with_unchanged_population_fails(self):
        client = FrozenClient(states=[FrozenClient.state(),
                                      FrozenClient.state(read_epoch=13)],
                              mutate_on_page=3)
        with self.assertRaisesRegex(ValueError, 'changed during staging'):
            stage_verified_core(self.root, client, page_size=1)
        self.assertEqual(client.state_reads, 2)
        self.assertFalse((self.root / 'latest.json').exists())

    def test_mode_and_generation_races_fail(self):
        for change in ({'mode': 'relational_v2'}, {'generation': 5}):
            with self.subTest(change=change):
                client = FrozenClient(states=[FrozenClient.state(), FrozenClient.state(**change)])
                with self.assertRaisesRegex(ValueError, 'changed during staging|frozen'):
                    stage_verified_core(self.root, client)
                self.assertFalse((self.root / 'latest.json').exists())

    def test_missing_or_invalid_state_fails_before_acquisition(self):
        invalid = [None, {}, FrozenClient.state(mode='legacy'),
                   FrozenClient.state(read_epoch=None),
                   FrozenClient.state(generation=True),
                   FrozenClient.state(read_epoch=-1),
                   FrozenClient.state(id='anotherstate000')]
        for state in invalid:
            with self.subTest(state=state):
                client = FrozenClient(states=[state])
                with self.assertRaises(ValueError):
                    stage_verified_core(self.root, client)
                self.assertEqual(client.page_reads, 0)

    def test_state_disappearing_after_stage_fails_closed(self):
        client = FrozenClient(states=[FrozenClient.state(), None])
        with self.assertRaisesRegex(ValueError, 'missing|invalid'):
            stage_verified_core(self.root, client)
        self.assertEqual(client.state_reads, 2)

    def test_unreadable_state_fails_closed(self):
        for states in ([RuntimeError('PB unavailable')],
                       [FrozenClient.state(), RuntimeError('PB unavailable')]):
            with self.subTest(states=states):
                client = FrozenClient(states=states)
                with self.assertRaises(RuntimeError):
                    stage_verified_core(self.root, client)
                self.assertFalse((self.root / 'latest.json').exists())


if __name__ == '__main__':
    unittest.main()

class DisposablePocketBaseConsistencyTests(unittest.TestCase):
    def test_frozen_state_boundary(self):
        import os
        from relational_fixture import Fixture
        from talent_ingest.relational_schema import migrate
        from talent_ingest.source_registry import path_for

        binary = os.getenv('TALENT_RELATIONAL_PB_BINARY')
        if not binary or not Path(binary).is_file():
            self.skipTest('disposable PocketBase 0.22.14 binary unavailable')
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        pb = Fixture()
        self.addCleanup(pb.close)
        people, companies = pb.seed([{'name': 'full_name', 'type': 'text'}],
                                    [{'full_name': 'Jane Tan'}])
        migrate(pb.client, dry_run=False)
        pb.client.request('POST', path_for('entity_write_state'),
                          FrozenClient.state(mode='legacy', read_epoch=0, generation=0))
        pb.client.request('POST', path_for('person_history'), {
            'person': people[0]['id'], 'company': companies[0]['id'],
            'role_title': 'Director', 'appointment_status': 'current',
        })
        pb.client.request('PATCH', path_for('entity_write_state', 'v2state00000001'),
                          {'mode': 'frozen'})
        result = stage_verified_core(root, pb.client, page_size=1)
        self.assertEqual(result['source_state']['read_epoch'], 0)
        self.assertEqual(result['status'], 'verified_unpublished')
        self.assertFalse((root / 'latest.json').exists())
