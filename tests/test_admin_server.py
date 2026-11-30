"""Test filesystem scans and decision-path validation in admin_server.

These unit tests do not exercise its HTTP routes."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class ScanPendingRoleDecisions(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('admin_server')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_decision(self, org_id, status, created_at, rel):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            'status': status, 'org_id': org_id, 'created_at': created_at, 'reviewer': 'Someone',
        }), encoding='utf-8')
        return path

    def scan(self):
        with patch.object(self.module, 'ROOT', self.root):
            return self.module._scan_pending_role_decisions()

    def test_only_ready_for_role_review_decisions_are_listed(self):
        self.write_decision('ORG1', 'ready_for_role_review', '2026-01-01T00:00:00Z',
                            'var/pb_cache/s1/reviews/r1/decisions/d1/decision.json')
        self.write_decision('ORG2', 'pending_review', '2026-01-02T00:00:00Z',
                            'var/pb_cache/s1/reviews/r2/decisions/d2/decision.json')
        self.write_decision('ORG3', 'pending_live_recheck', '2026-01-03T00:00:00Z',
                            'var/pb_cache/s1/reviews/r3/decisions/d3/decision.json')
        results = self.scan()
        self.assertEqual([r['org_id'] for r in results], ['ORG1'])

    def test_results_are_sorted_newest_first(self):
        self.write_decision('OLD', 'ready_for_role_review', '2026-01-01T00:00:00Z',
                            'var/pb_cache/s1/reviews/r1/decisions/d1/decision.json')
        self.write_decision('NEW', 'ready_for_role_review', '2026-06-01T00:00:00Z',
                            'var/pb_cache/s1/reviews/r2/decisions/d2/decision.json')
        results = self.scan()
        self.assertEqual([r['org_id'] for r in results], ['NEW', 'OLD'])

    def test_a_corrupted_decision_file_is_skipped_not_raised(self):
        good = self.root / 'var/pb_cache/s1/reviews/r1/decisions/d1/decision.json'
        good.parent.mkdir(parents=True, exist_ok=True)
        good.write_text('{not valid json', encoding='utf-8')
        self.write_decision('ORG1', 'ready_for_role_review', '2026-01-01T00:00:00Z',
                            'var/pb_cache/s1/reviews/r2/decisions/d2/decision.json')
        results = self.scan()  # must not raise despite the corrupted sibling
        self.assertEqual([r['org_id'] for r in results], ['ORG1'])

    def test_empty_tree_returns_an_empty_list(self):
        self.assertEqual(self.scan(), [])

    def test_decision_path_in_the_result_is_the_resolved_absolute_path(self):
        path = self.write_decision('ORG1', 'ready_for_role_review', '2026-01-01T00:00:00Z',
                                   'var/pb_cache/s1/reviews/r1/decisions/d1/decision.json')
        results = self.scan()
        self.assertEqual(Path(results[0]['decision_path']), path.resolve())


class RequireDecisionJsonUnderPbCache(unittest.TestCase):
    """/role-decisions/template and /role-decisions/apply take a browser-supplied decision_path
    and (respectively) read it as JSON or derive a directory to write into. Unconstrained, that's
    an arbitrary-file-read and arbitrary-directory-write reachable by any admin-role token. These
    tests lock in that only a real decision.json under var/pb_cache/ is accepted."""

    def setUp(self):
        self.module = importlib.import_module('admin_server')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_root = (self.root / 'var' / 'pb_cache').resolve()
        self.patcher = patch.multiple(self.module, ROOT=self.root, _PB_CACHE_ROOT=self.cache_root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_a_real_decision_json_under_pb_cache_is_accepted(self):
        good = self.cache_root / 's1' / 'reviews' / 'r1' / 'decisions' / 'd1' / 'decision.json'
        good.parent.mkdir(parents=True, exist_ok=True)
        good.write_text('{}', encoding='utf-8')
        resolved = self.module._require_decision_json_under_pb_cache(str(good))
        self.assertEqual(resolved, good.resolve())

    def test_a_path_outside_pb_cache_is_rejected(self):
        outside = self.root / 'secrets.json'
        outside.write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.module._require_decision_json_under_pb_cache(str(outside))

    def test_a_traversal_path_escaping_pb_cache_is_rejected(self):
        traversal = str(self.cache_root / '..' / '..' / 'etc' / 'passwd')
        with self.assertRaises(ValueError):
            self.module._require_decision_json_under_pb_cache(traversal)

    def test_a_differently_named_file_inside_pb_cache_is_rejected(self):
        """Even inside the allowed tree, only decision.json itself is a valid target - not an
        arbitrary sibling file (e.g. .env dropped there, or another review's staged input)."""
        sneaky = self.cache_root / 's1' / 'reviews' / 'r1' / 'decisions' / 'd1' / 'other.json'
        sneaky.parent.mkdir(parents=True, exist_ok=True)
        sneaky.write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.module._require_decision_json_under_pb_cache(str(sneaky))

    def test_the_pb_cache_root_itself_named_decision_json_is_not_accepted_as_its_own_parent(self):
        """Guards against a degenerate decision_path of just 'decision.json' with no parent
        directory resolving relative to something outside the tree."""
        with self.assertRaises(ValueError):
            self.module._require_decision_json_under_pb_cache('decision.json')


if __name__ == '__main__':
    unittest.main()
