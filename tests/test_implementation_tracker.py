import copy
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'implementation_tracker.py'


class ImplementationTrackerTests(unittest.TestCase):
    def api(self):
        self.assertTrue(SCRIPT.exists(), 'Tracker implementation has not been created')
        spec = importlib.util.spec_from_file_location('tracker', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def sample(self):
        return {'updated_at': '', 'events': [], 'stages': [
            {'id': 'S00', 'depends_on': [], 'tasks': [
                {'id': 'S00.1', 'status': 'pending', 'evidence': [], 'note': '', 'owner': ''}]},
            {'id': 'S01', 'depends_on': ['S00'], 'tasks': [
                {'id': 'S01.1', 'status': 'pending', 'evidence': [], 'note': '', 'owner': ''}]}
        ]}

    def test_dependency_blocks_premature_start(self):
        api = self.api()
        with self.assertRaisesRegex(ValueError, 'dependency'):
            api.update(self.sample(), 'S01.1', 'in_progress', 'agent', 'start', [])

    def test_done_requires_evidence_and_is_atomic_on_failure(self):
        api = self.api()
        data = self.sample()
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, 'evidence'):
            api.update(data, 'S00.1', 'done', 'agent', 'finished', [])
        self.assertEqual(data, before)

    def test_completion_unlocks_next_stage_and_records_event(self):
        api = self.api()
        data = self.sample()
        api.update(data, 'S00.1', 'done', 'agent', 'verified', ['tests: 4 passed'])
        api.update(data, 'S01.1', 'in_progress', 'agent', 'next', [])
        self.assertEqual(api.stage_status(data['stages'][0]), 'done')
        self.assertEqual(api.stage_status(data['stages'][1]), 'in_progress')
        self.assertEqual(len(data['events']), 2)

    def test_cannot_reopen_dependency_while_dependent_is_active(self):
        api = self.api()
        data = self.sample()
        api.update(data, 'S00.1', 'done', 'agent', 'verified', ['test log'])
        api.update(data, 'S01.1', 'in_progress', 'agent', 'next', [])
        with self.assertRaisesRegex(ValueError, 'dependent'):
            api.update(data, 'S00.1', 'pending', 'agent', 'reopen', [])

    def test_blocked_requires_reason(self):
        api = self.api()
        with self.assertRaisesRegex(ValueError, 'reason'):
            api.update(self.sample(), 'S00.1', 'blocked', 'agent', '', [])

    def test_parallel_implementation_does_not_unlock_integration(self):
        api = self.api()
        data = self.sample()
        stage = data['stages'][1]
        stage['implementation_depends_on'] = []
        api.update_delivery(data, 'S01', 'implementation', 'done', 'agent', 'local only', ['local tests'])
        self.assertEqual(data['stages'][1]['delivery']['implementation']['status'], 'done')
        self.assertEqual(api.stage_status(stage), 'pending')
        with self.assertRaisesRegex(ValueError, 'dependency'):
            api.update(data, 'S01.1', 'in_progress', 'agent', 'integrate', [])
        with self.assertRaisesRegex(ValueError, 'integration'):
            api.update_delivery(data, 'S01', 'production', 'done', 'agent', 'live', ['deployment'])

    def test_delivery_requires_opt_in_and_evidence(self):
        api = self.api()
        data = self.sample()
        with self.assertRaisesRegex(ValueError, 'parallel'):
            api.update_delivery(data, 'S01', 'implementation', 'in_progress', 'agent', 'build', [])
        data['stages'][1]['implementation_depends_on'] = []
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, 'evidence'):
            api.update_delivery(data, 'S01', 'implementation', 'done', 'agent', '', [])
        self.assertEqual(data, before)

    def test_active_implementation_blocks_foundation_reopen(self):
        api = self.api()
        data = self.sample()
        data['stages'][1]['implementation_depends_on'] = ['S00']
        with self.assertRaisesRegex(ValueError, 'dependency'):
            api.update_delivery(data, 'S01', 'implementation', 'in_progress', 'agent', 'build', [])
        api.update(data, 'S00.1', 'done', 'agent', 'foundation', ['tests'])
        api.update_delivery(data, 'S01', 'implementation', 'in_progress', 'agent', 'build', [])
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, 'dependency'):
            api.update(data, 'S00.1', 'pending', 'agent', 'reopen', [])
        self.assertEqual(data, before)

    def test_production_evidence_does_not_replace_integration(self):
        api = self.api()
        data = self.sample()
        api.update(data, 'S00.1', 'done', 'agent', 'foundation', ['tests'])
        api.update(data, 'S01.1', 'done', 'agent', 'integrated', ['integration tests'])
        api.update_delivery(data, 'S01', 'production', 'done', 'agent', 'accepted', ['rollout record'])
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, 'integration'):
            api.update(data, 'S01.1', 'pending', 'agent', 'reopen', [])
        self.assertEqual(data, before)

    def test_embedded_json_cannot_close_script(self):
        api = self.api()
        payload = {'note': '</script><script>alert(1)</script>'}
        encoded = api.safe_json(payload)
        self.assertNotIn('</script>', encoded)
        self.assertEqual(json.loads(encoded), payload)


if __name__ == '__main__':
    unittest.main()
