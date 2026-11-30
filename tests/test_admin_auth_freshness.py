"""Legacy admin routes must revalidate tokens after role/password changes."""
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError


ROOT=Path(__file__).resolve().parents[1]
SPEC=importlib.util.spec_from_file_location('admin_server_auth_freshness',ROOT/'scripts/admin_server.py')
SERVER=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SERVER)


class Reply:
    status=200

    def __init__(self,data):
        self.data=data

    def __enter__(self):
        return self

    def __exit__(self,*args):
        return False

    def read(self):
        return json.dumps(self.data).encode()


def unauthorized(url):
    error=HTTPError(url,401,'Unauthorized',{},None)
    error.close()
    return error


class AdminAuthFreshnessTests(unittest.TestCase):
    def setUp(self):
        SERVER._token_cache.clear()
        self.addCleanup(SERVER._token_cache.clear)
        log_patch=patch.object(SERVER,'log')
        self.log=log_patch.start()
        self.addCleanup(log_patch.stop)

    def cached(self,role='admin',identity='stale@example.test'):
        SERVER._token_cache['synthetic-token']=(role,identity,time.monotonic()+3600)

    def fresh_reply(self,accepted_endpoint,record):
        def open_request(request,timeout):
            if request.full_url.endswith(accepted_endpoint):
                return Reply(record)
            raise unauthorized(request.full_url)
        return open_request

    def test_revoked_token_cannot_reuse_cached_admin_or_identity(self):
        self.cached()
        with patch.object(SERVER,'urlopen',side_effect=unauthorized('https://pb.invalid')) as opened:
            role=SERVER._verify_token('synthetic-token')
        self.assertIsNone(role)
        self.assertFalse(SERVER._role_at_least(role,'admin'))
        self.assertEqual(opened.call_count,3)
        self.assertEqual(SERVER._token_identity('synthetic-token'),'unknown')

    def test_cached_admin_is_downgraded_to_current_stored_role(self):
        self.cached()
        response={'record':{'id':'synthetic-user','email':'current@example.test','role':'user'}}
        with patch.object(SERVER,'urlopen',side_effect=self.fresh_reply('/api/collections/users/auth-refresh',response)) as opened:
            role=SERVER._verify_token('synthetic-token')
        self.assertEqual(role,'user')
        self.assertFalse(SERVER._role_at_least(role,'admin'))
        self.assertTrue(SERVER._role_at_least(role,'user'))
        self.assertEqual(opened.call_count,3)
        self.assertEqual(SERVER._token_identity('synthetic-token'),'current@example.test')

    def test_each_request_revalidates_and_retains_action_identity(self):
        response={'record':{'id':'synthetic-user','email':'current@example.test','role':'admin'}}
        with patch.object(SERVER,'urlopen',side_effect=self.fresh_reply('/api/collections/users/auth-refresh',response)) as opened:
            self.assertEqual(SERVER._verify_token('synthetic-token'),'admin')
            self.assertEqual(SERVER._verify_token('synthetic-token'),'admin')
        self.assertEqual(opened.call_count,6)
        self.assertEqual(SERVER._token_identity('synthetic-token'),'current@example.test')
        self.assertEqual(SERVER._token_identity(None),'unauthenticated')
        self.assertEqual(SERVER._token_identity('not-verified'),'unknown')

    def test_pocketbase_outage_fails_closed_instead_of_reusing_cache(self):
        self.cached('superuser')
        with patch.object(SERVER,'urlopen',side_effect=URLError('Synthetic offline')) as opened:
            self.assertIsNone(SERVER._verify_token('synthetic-token'))
        self.assertEqual(opened.call_count,3)
        self.assertEqual(SERVER._token_identity('synthetic-token'),'unknown')

    def test_existing_current_user_and_superuser_tiers_are_preserved(self):
        cases=[
            ('/api/collections/_superusers/auth-refresh',{'record':{'id':'modern-admin','email':'modern@example.test'}},'superuser'),
            ('/api/admins/auth-refresh',{'admin':{'id':'legacy-admin','email':'legacy@example.test'}},'superuser'),
            ('/api/collections/users/auth-refresh',{'record':{'id':'app-admin','email':'admin@example.test','role':'admin'}},'admin'),
            ('/api/collections/users/auth-refresh',{'record':{'id':'app-reader','email':'reader@example.test','role':'user'}},'user'),
        ]
        for endpoint,payload,expected in cases:
            with self.subTest(endpoint=endpoint,expected=expected):
                self.cached('superuser')
                with patch.object(SERVER,'urlopen',side_effect=self.fresh_reply(endpoint,payload)) as opened:
                    self.assertEqual(SERVER._verify_token('synthetic-token'),expected)
                self.assertGreater(opened.call_count,0)
                self.assertEqual(SERVER._token_identity('synthetic-token'),(payload.get('record') or payload['admin'])['email'])

    def test_inflight_fresh_verification_preserves_verified_action_identity(self):
        self.cached(identity='already-verified@example.test')
        entered=threading.Event()
        release=threading.Event()
        def refresh(request,timeout):
            if not request.full_url.endswith('/api/collections/users/auth-refresh'):
                raise unauthorized(request.full_url)
            entered.set()
            if not release.wait(3):
                raise TimeoutError('Synthetic test did not release refresh')
            return Reply({'record':{'id':'current-admin','email':'fresh@example.test','role':'admin'}})
        with patch.object(SERVER,'urlopen',side_effect=refresh):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending=pool.submit(SERVER._verify_token,'synthetic-token')
                try:
                    self.assertTrue(entered.wait(3),'Refresh request did not begin')
                    self.assertEqual(SERVER._token_identity('synthetic-token'),'already-verified@example.test')
                finally:
                    release.set()
                self.assertEqual(pending.result(timeout=3),'admin')
        self.assertEqual(SERVER._token_identity('synthetic-token'),'fresh@example.test')


if __name__=='__main__':
    unittest.main()
