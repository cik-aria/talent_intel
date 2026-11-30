"""HTTP-level checks for admin_server.py: job input validation and CORS."""
import importlib
import json
from pathlib import Path
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class AdminHttp(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module('admin_server')
        self.started = []

        def fake_start(job_id, cmd):
            self.started.append(cmd)
            return {'job_id': job_id}
        patches = [patch.object(self.module, '_verify_token', lambda token: 'superuser'),
                   patch.object(self.module, '_start_job', fake_start),
                   patch.object(self.module, '_load_companies', lambda: [{'batch_name': 'B1'}])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.module.AdminHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:%d' % self.server.server_address[1]

    def post(self, body, **headers):
        return requests.post(self.url + '/job/refresh', json=body, timeout=10,
                             headers={'Authorization': 'Bearer x', **headers})

    def test_phases_must_be_small_integers(self):
        for bad in (['1; touch /tmp/pwned #'], [True], ['1'], [9], [], 'abc', None):
            with self.subTest(phases=bad):
                self.assertEqual(self.post({'phases': bad}).status_code, 400)
        self.assertEqual(self.started, [])

    def test_batch_names_must_exist(self):
        self.assertEqual(self.post({'batches': ['nope; id'], 'phases': [1]}).status_code, 400)
        self.assertEqual(self.started, [])

    def test_valid_request_starts_one_quoted_job(self):
        response = self.post({'batches': ['B1'], 'phases': [1, 2]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0][:2], ['bash', '-c'])

    def test_cors_only_for_listed_origins(self):
        with patch.dict('os.environ', {'ADMIN_ALLOWED_ORIGINS': 'https://app.example.com'}):
            ok = requests.options(self.url + '/job/refresh', headers={'Origin': 'https://app.example.com'}, timeout=10)
            bad = requests.options(self.url + '/job/refresh', headers={'Origin': 'https://evil.example.net'}, timeout=10)
        self.assertEqual(ok.headers.get('Access-Control-Allow-Origin'), 'https://app.example.com')
        self.assertIsNone(bad.headers.get('Access-Control-Allow-Origin'))
        self.assertNotEqual(ok.headers.get('Access-Control-Allow-Origin'), '*')


if __name__ == '__main__':
    unittest.main()
