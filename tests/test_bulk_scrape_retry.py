"""Test bounded Firecrawl retries for transient failures.

Permanent errors are not retried. HTTP calls and delays are mocked."""
import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def _response(status_code, json_body=None, headers=None):
    r = Mock(spec=requests.Response)
    r.status_code = status_code
    r.ok = 200 <= status_code < 300
    r.json.return_value = json_body or {}
    r.headers = headers or {}
    r.text = ''
    return r


class FcRequestRetry(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('bulk_scrape_rosters')

    def test_a_transient_status_is_retried_and_can_eventually_succeed(self):
        responses = [_response(429), _response(503), _response(200, {'ok': True})]
        with patch.object(self.module.requests, 'post', side_effect=responses) as post_mock, \
             patch.object(self.module.time, 'sleep') as sleep_mock:
            result = self.module._fc_request('scrape', {'url': 'https://example.com'}, timeout=10)
        self.assertEqual(post_mock.call_count, 3)
        self.assertTrue(result.ok)
        self.assertEqual(sleep_mock.call_count, 2, 'must back off before each retry, not just after the last one')

    def test_a_permanent_client_error_is_returned_immediately_without_retrying(self):
        with patch.object(self.module.requests, 'post', return_value=_response(404)) as post_mock, \
             patch.object(self.module.time, 'sleep') as sleep_mock:
            result = self.module._fc_request('scrape', {'url': 'https://example.com'}, timeout=10)
        post_mock.assert_called_once()
        sleep_mock.assert_not_called()
        self.assertEqual(result.status_code, 404)

    def test_retries_are_bounded_not_infinite(self):
        with patch.object(self.module.requests, 'post', return_value=_response(503)) as post_mock, \
             patch.object(self.module.time, 'sleep'):
            result = self.module._fc_request('scrape', {'url': 'https://example.com'}, timeout=10)
        self.assertEqual(post_mock.call_count, self.module.FC_MAX_RETRIES + 1)
        self.assertEqual(result.status_code, 503, 'exhausted retries must return the last response, not raise')

    def test_a_network_exception_is_retried_then_raised_as_runtimeerror_once_exhausted(self):
        with patch.object(self.module.requests, 'post',
                          side_effect=requests.ConnectionError('boom')) as post_mock, \
             patch.object(self.module.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                self.module._fc_request('map', {'url': 'https://example.com'}, timeout=10)
        self.assertEqual(post_mock.call_count, self.module.FC_MAX_RETRIES + 1)

    def test_a_network_exception_followed_by_success_is_not_raised(self):
        with patch.object(self.module.requests, 'post',
                          side_effect=[requests.ConnectionError('boom'), _response(200, {'links': []})]), \
             patch.object(self.module.time, 'sleep'):
            result = self.module._fc_request('map', {'url': 'https://example.com'}, timeout=10)
        self.assertTrue(result.ok)

    def test_retry_after_header_is_honoured_over_exponential_backoff(self):
        responses = [_response(429, headers={'Retry-After': '7'}), _response(200, {'links': []})]
        with patch.object(self.module.requests, 'post', side_effect=responses), \
             patch.object(self.module.time, 'sleep') as sleep_mock:
            self.module._fc_request('map', {'url': 'https://example.com'}, timeout=10)
        sleep_mock.assert_called_once_with(7.0)

    def test_a_non_numeric_retry_after_falls_back_to_backoff_instead_of_crashing(self):
        responses = [_response(429, headers={'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT'}),
                     _response(200, {'links': []})]
        with patch.object(self.module.requests, 'post', side_effect=responses), \
             patch.object(self.module.time, 'sleep') as sleep_mock:
            self.module._fc_request('map', {'url': 'https://example.com'}, timeout=10)
        sleep_mock.assert_called_once()
        self.assertIsInstance(sleep_mock.call_args[0][0], float)


class FcMapAndScrapeBehaviourUnchanged(unittest.TestCase):
    """_fc_map/_fc_scrape's external contract (return shape, error reporting) must not change -
    only the transient-failure handling underneath them does."""

    def setUp(self):
        self.module = importlib.import_module('bulk_scrape_rosters')

    def test_fc_map_still_raises_runtimeerror_on_a_permanent_http_error(self):
        with patch.object(self.module.requests, 'post', return_value=_response(404)), \
             patch.object(self.module.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                self.module._fc_map('https://example.com')

    def test_fc_map_returns_links_on_success_after_a_transient_retry(self):
        responses = [_response(503), _response(200, {'links': ['https://example.com/board']})]
        with patch.object(self.module.requests, 'post', side_effect=responses), \
             patch.object(self.module.time, 'sleep'):
            links = self.module._fc_map('https://example.com')
        self.assertEqual(links, ['https://example.com/board'])

    def test_fc_scrape_still_returns_an_error_string_not_an_exception_on_permanent_failure(self):
        with patch.object(self.module.requests, 'post', return_value=_response(404)), \
             patch.object(self.module.time, 'sleep'):
            result = self.module._fc_scrape('https://example.com')
        self.assertTrue(result.startswith('ERROR'))

    def test_fc_scrape_returns_markdown_on_success_after_a_transient_retry(self):
        responses = [_response(429), _response(200, {'data': {'markdown': '# Board'}})]
        with patch.object(self.module.requests, 'post', side_effect=responses), \
             patch.object(self.module.time, 'sleep'):
            result = self.module._fc_scrape('https://example.com')
        self.assertEqual(result, '# Board')

    def test_fc_scrape_reports_exhausted_retries_as_an_error_string_not_a_crash(self):
        with patch.object(self.module.requests, 'post',
                          side_effect=requests.Timeout('too slow')), \
             patch.object(self.module.time, 'sleep'):
            result = self.module._fc_scrape('https://example.com')
        self.assertTrue(result.startswith('ERROR'))


if __name__ == '__main__':
    unittest.main()
