"""Adapt the UI projection server to a configured PocketBase instance.

Reuses session validation, projections and edit forwarding from UiApplication.
ProductionUiClient does not enforce the test-database marker, so callers must
provide the intended server URL and credentials explicitly. Cache files remain
private and cannot be placed under public/."""
import threading
from pathlib import Path
import requests
from .ui_server import UiApplication, PUBLIC


class ProductionUiClient:
    def __init__(self, url, token):
        self.url = url.rstrip('/')
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers['Authorization'] = 'Bearer ' + token

    def assert_sandbox(self):
        pass

    def request(self, method, path, body=None, allow_missing=False):
        response = self.session.request(method, self.url + path, json=body, timeout=60, allow_redirects=False)
        if allow_missing and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f'PocketBase {method} {path}: HTTP {response.status_code}')
        return response.json()

    def collection(self, name):
        return self.request('GET', '/api/collections/' + name, allow_missing=True)

    def records(self, name):
        rows = []
        page = 1
        while True:
            data = self.request('GET', f'/api/collections/{name}/records?perPage=500&page={page}&sort=id')
            rows.extend(data['items'])
            if page >= data['totalPages']:
                return rows
            page += 1


class ProductionUiApplication(UiApplication):
    def __init__(self, client, cache_root, *, jobs_root=None):
        self.client = client
        self.cache_root = Path(cache_root).resolve()
        if self.cache_root.is_relative_to(PUBLIC.resolve()):
            raise ValueError('private cache cannot be in public')
        self.jobs_root = Path(jobs_root).resolve() if jobs_root else None
        self.lock = threading.Lock()
        self.cached = {}
