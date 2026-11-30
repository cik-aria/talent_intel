"""Unit tests for scripts/prepare_and_apply_role_decisions.py - the chaining script behind the
browser-triggered apply flow in public/role-review.html (via admin_server.py's job runner).

Does not re-verify record_role_decisions or apply_ready's own correctness (covered in
tests/test_role_decisions.py and tests/test_apply.py/test_apply_integration.py) - only that this
script sequences them correctly and never reports an ambiguous or misleading outcome.
"""
import importlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import test_role_decisions as role_fixtures

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class PrepareAndApplyRoleDecisions(role_fixtures.RoleDecisionFixture):
    def setUp(self):
        super().setUp()
        self.script = importlib.import_module('prepare_and_apply_role_decisions')

    def test_an_incomplete_spec_is_recorded_but_never_applied(self):
        """A row left `pending` (or `defer`) must never reach the apply subprocess - the script
        must not guess at completeness."""
        template = self.role_template()
        input_path = self.save(template)  # every row still 'pending'
        with patch('talent_ingest.pocketbase.Client.from_env', return_value=Mock()) as client_mock, \
             patch.object(self.script.subprocess, 'run') as run_mock, patch('builtins.print'):
            code = self.script.main(['--input', str(input_path)])
        client_mock.assert_called_once()
        run_mock.assert_not_called()
        self.assertEqual(code, 5)

    def test_dry_run_never_applies_even_when_the_spec_is_complete(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                   effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        input_path = self.save(template)
        with patch('talent_ingest.pocketbase.Client.from_env',
                  return_value=Mock(get_json=lambda path, params: {'revision': 0})), \
             patch.object(self.script.subprocess, 'run') as run_mock, patch('builtins.print'):
            code = self.script.main(['--input', str(input_path), '--dry-run'])
        run_mock.assert_not_called()
        self.assertEqual(code, 0)

    def test_a_ready_spec_is_applied_and_the_combined_report_reflects_the_apply_outcome(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                   effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        input_path = self.save(template)
        applied_report = {'database_update': 'applied', 'cache_refresh': 'succeeded', 'apply_result': {}}
        fake_proc = Mock(returncode=0, stdout=json.dumps(applied_report), stderr='')
        with patch('talent_ingest.pocketbase.Client.from_env',
                  return_value=Mock(get_json=lambda path, params: {'revision': 0})), \
             patch.object(self.script.subprocess, 'run', return_value=fake_proc) as run_mock, \
             patch('builtins.print'):
            code = self.script.main(['--input', str(input_path)])
        self.assertEqual(code, 0)
        run_mock.assert_called_once()
        # the subprocess must be invoked against the freshly-recorded role_decision_path, not a
        # stale or guessed one
        called_args = run_mock.call_args[0][0]
        self.assertIn('--role-decision', called_args)

    def test_apply_subprocess_failure_exit_code_is_relayed_not_swallowed(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                   effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        input_path = self.save(template)
        discrepancy_report = {'database_update': 'applied_with_discrepancy', 'cache_refresh': 'succeeded'}
        fake_proc = Mock(returncode=4, stdout=json.dumps(discrepancy_report), stderr='')
        with patch('talent_ingest.pocketbase.Client.from_env',
                  return_value=Mock(get_json=lambda path, params: {'revision': 0})), \
             patch.object(self.script.subprocess, 'run', return_value=fake_proc), \
             patch('builtins.print'):
            code = self.script.main(['--input', str(input_path)])
        self.assertEqual(code, 4, 'a discrepancy exit code from apply_role_decisions.py must not be silently normalised to 0 or 1')

    def test_unparseable_apply_output_is_reported_not_hidden(self):
        template = self.role_template()
        template['reviewer'] = 'Test Reviewer'
        template['rows'][0].update(action='add_role', rationale='Confirmed via official page',
                                   effective_on='2026-01-15', evidence_urls=['https://www.cimb.com/profile'])
        input_path = self.save(template)
        fake_proc = Mock(returncode=1, stdout='not json', stderr='traceback here')
        with patch('talent_ingest.pocketbase.Client.from_env',
                  return_value=Mock(get_json=lambda path, params: {'revision': 0})), \
             patch.object(self.script.subprocess, 'run', return_value=fake_proc), \
             patch('builtins.print') as print_mock:
            self.script.main(['--input', str(input_path)])
        printed = print_mock.call_args[0][0]
        self.assertIn('traceback here', printed)

    def test_a_stale_decision_hash_is_reported_as_a_record_failure_not_a_crash(self):
        """record_role_decisions raises ValueError on a tampered/stale input - the script must
        turn that into a clean, distinct exit code and JSON report, not an uncaught traceback."""
        template = self.role_template()
        template['decision_sha256'] = 'deadbeef' * 8  # deliberately wrong
        input_path = self.save(template)
        with patch.object(self.script.subprocess, 'run') as run_mock, \
             patch('builtins.print') as print_mock:
            code = self.script.main(['--input', str(input_path)])
        run_mock.assert_not_called()
        self.assertEqual(code, 6)
        self.assertIn('error', print_mock.call_args[0][0])


if __name__ == '__main__':
    unittest.main()
