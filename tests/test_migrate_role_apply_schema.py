"""Test schema-update retries with mocked PocketBase responses.

Only retryable schema-settle failures should trigger another attempt."""
import importlib
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def make_response(status_code, json_body=None, text=''):
    response = Mock(status_code=status_code, text=text or str(json_body))
    if json_body is not None:
        response.json.return_value = json_body
    else:
        response.json.side_effect = ValueError('no json body')
    return response


class SettleRaceDiscrimination(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('migrate_role_apply_schema')

    def test_empty_data_400_is_the_settle_race(self):
        response = make_response(400, {'code': 400, 'message': 'Failed to update the collection.', 'data': {}})
        self.assertTrue(self.module._is_opaque_settle_race(response))

    def test_populated_data_400_is_a_genuine_validation_error_never_retried(self):
        response = make_response(400, {'code': 400, 'message': 'Something went wrong.',
                                       'data': {'schema': {'3': {'name': {'code': 'validation_field_invalid_relation'}}}}})
        self.assertFalse(self.module._is_opaque_settle_race(response))

    def test_200_is_never_treated_as_the_race(self):
        response = make_response(200, {'id': 'abc'})
        self.assertFalse(self.module._is_opaque_settle_race(response))

    def test_non_json_body_is_never_treated_as_the_race(self):
        response = make_response(400, json_body=None, text='<html>gateway error</html>')
        self.assertFalse(self.module._is_opaque_settle_race(response))

    def test_other_status_codes_are_never_treated_as_the_race(self):
        for code in (401, 403, 404, 500, 502):
            with self.subTest(status=code):
                response = make_response(code, {'data': {}})
                self.assertFalse(self.module._is_opaque_settle_race(response))


class SettleRetryBehaviour(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('migrate_role_apply_schema')

    def test_retries_the_settle_race_and_succeeds_once_it_clears(self):
        race = make_response(400, {'code': 400, 'message': 'Failed to update the collection.', 'data': {}})
        success = make_response(200, {'id': 'abc'})
        with patch.object(self.module.requests, 'patch', side_effect=[race, race, success]) as patched, \
             patch('time.sleep'):
            result = self.module._patch_collection_with_settle_retry('http://x/api/collections/people', {}, {})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(patched.call_count, 3)

    def test_never_retries_a_genuine_validation_error(self):
        validation_error = make_response(400, {'code': 400, 'message': 'Something went wrong.',
                                               'data': {'schema': {'0': {'name': {'code': 'validation_required'}}}}})
        with patch.object(self.module.requests, 'patch', return_value=validation_error) as patched, \
             patch('time.sleep') as sleep_mock:
            result = self.module._patch_collection_with_settle_retry('http://x/api/collections/people', {}, {})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(patched.call_count, 1, 'a genuine validation error must not be retried')
        sleep_mock.assert_not_called()

    def test_gives_up_after_the_retry_budget_and_returns_the_last_response(self):
        race = make_response(400, {'code': 400, 'message': 'Failed to update the collection.', 'data': {}})
        with patch.object(self.module.requests, 'patch', return_value=race) as patched, \
             patch('time.sleep'):
            result = self.module._patch_collection_with_settle_retry(
                'http://x/api/collections/people', {}, {}, retries=3)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(patched.call_count, 3)


class CommittedWriteUncertainError(unittest.TestCase):
    """Check that exhausted retries report the observed server state rather than
    assuming the write did not commit."""

    def setUp(self):
        self.module = importlib.import_module('migrate_role_apply_schema')

    def test_reports_the_actual_re_read_state_not_just_failure(self):
        failure = make_response(400, {'code': 400, 'message': 'Failed to update the collection.', 'data': {}})
        re_read = make_response(200, {'schema': [{'name': 'slug'}, {'name': 'revision'}],
                                      'updateRule': '(@request.auth.role = "admin") && @request.data.revision:isset = false'})
        with patch.object(self.module.requests, 'get', return_value=re_read):
            message = self.module._committed_write_uncertain_error(
                'update people collection', failure, 'http://x', {}, 'people')
        self.assertIn('may have PARTLY OR FULLY LANDED', message)
        self.assertIn('revision', message)
        self.assertIn('re-running is safe and idempotent', message.lower())

    def test_degrades_gracefully_when_the_re_read_itself_fails(self):
        failure = make_response(400, {'code': 400, 'message': 'Failed to update the collection.', 'data': {}})
        with patch.object(self.module.requests, 'get', side_effect=self.module.requests.exceptions.RequestException('timeout')):
            message = self.module._committed_write_uncertain_error(
                'update people collection', failure, 'http://x', {}, 'people')
        self.assertIn('could not re-read people', message)


if __name__ == '__main__':
    unittest.main()
