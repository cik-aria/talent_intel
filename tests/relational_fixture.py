"""Disposable PB 0.22.14 fixture; private artifacts retained for reproducible evidence."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time
import uuid
import requests

from talent_ingest.relational_schema import SandboxClient

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BINARY = ROOT / 'var/relational_migration/runtime-0.22.14/pocketbase.exe'


class Fixture:
    def __init__(self, hooks=None):
        self.binary = Path(os.getenv('TALENT_RELATIONAL_PB_BINARY', str(DEFAULT_BINARY)))
        if not self.binary.is_file():
            raise RuntimeError('PB 0.22.14 binary required; configure TALENT_RELATIONAL_PB_BINARY')
        version = subprocess.run([str(self.binary), '--version'], capture_output=True, text=True, check=True).stdout
        if '0.22.14' not in version:
            raise RuntimeError('exact PocketBase 0.22.14 rehearsal required')
        self.root = ROOT / 'var/relational_migration/rehearsals' / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.data = self.root / 'pb_data'
        self.hooks = self.root / 'pb_hooks'; self.hooks.mkdir()
        if hooks:
            shutil.copy2(hooks, self.hooks / Path(hooks).name)
        self.email = 'migration@example.com'
        self.password = 'Fixture9_' + secrets.token_urlsafe(32)
        subprocess.run([str(self.binary), 'migrate', 'up', '--dir', str(self.data)], capture_output=True, check=True)
        created = subprocess.run([str(self.binary), 'admin', 'create', '--dir', str(self.data), '--', self.email, self.password],
                                 capture_output=True, text=True, check=True)
        if 'Error:' in created.stdout:
            raise RuntimeError('Disposable admin creation failed; no server started')
        try:
            self.start()
        except Exception:
            self.close()
            raise

    def start(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        self.url = 'http://127.0.0.1:' + str(port)
        self.log = (self.root / 'server.log').open('ab')
        self.process = subprocess.Popen([str(self.binary), 'serve', '--http', '127.0.0.1:' + str(port),
                                         '--dir', str(self.data), '--hooksDir', str(self.hooks)],
                                        stdout=self.log, stderr=self.log)
        for _ in range(100):
            try:
                if requests.get(self.url + '/api/health', timeout=.2).status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(.1)
        else:
            self.close(); raise RuntimeError('isolated PocketBase failed to start; see private server.log')
        response = requests.post(self.url + '/api/admins/auth-with-password',
                                 json={'identity': self.email, 'password': self.password}, timeout=10)
        response.raise_for_status()
        self.token = response.json()['token']
        self.client = SandboxClient(self.url, self.token)

    def close(self):
        if getattr(self, 'process', None) and self.process.poll() is None:
            self.process.terminate(); self.process.wait(timeout=15)
        if getattr(self, 'log', None): self.log.close()

    def seed(self, people_fields, people):
        for name, fields in [('talent_migration_sandbox', [{'name': 'purpose', 'type': 'text'}]),
                             ('people', people_fields), ('organisations', [
                                 {'name': 'org_id', 'type': 'text'}, {'name': 'name', 'type': 'text'},
                                 {'name': 'website', 'type': 'text'}, {'name': 'leadership_url', 'type': 'text'}])]:
            self.client.request('POST', '/api/collections', {'name': name, 'type': 'base', 'schema': fields,
                'listRule': None, 'viewRule': None, 'createRule': None, 'updateRule': None, 'deleteRule': None})
        self.client.request('POST', '/api/collections/talent_migration_sandbox/records', {'purpose': 'relational-shadow-only'})
        org = self.client.request('POST', '/api/collections/organisations/records', {'org_id': 'ORG001', 'name': 'Synthetic company'})
        records = [self.client.request('POST', '/api/collections/people/records', p) for p in people]
        return records, [org]

    def restore_copy(self):
        self.close()
        backup = self.root / 'consistent_backup'
        shutil.copytree(self.data, backup)
        restored = self.root / 'restored_pb_data'
        shutil.copytree(backup, restored)
        bundle = self.root / 'bundle'
        if bundle.exists():
            shutil.copytree(bundle, self.root / 'consistent_backup_bundle')
            self.restored_bundle = self.root / 'restored_bundle'
            shutil.copytree(self.root / 'consistent_backup_bundle', self.restored_bundle)
        self.data = restored
        self.start()


def historical_snapshot(people, orgs):
    from talent_ingest.pocketbase import checksum
    result = {'schema_version': 1, 'kind': 'pb_snapshot', 'authority': 'pocketbase',
              'source_url': 'http://127.0.0.1:8090', 'fetched_at': '2026-09-15T00:00:00Z',
              'collections': {'people': people, 'organisations': orgs, 'deletions': []}}
    result['sha256'] = checksum(result)
    return result
