"""Create the application schema in a disposable local PocketBase instance.

Requires an existing PocketBase administrator and the supplied hooks. Creates
base and relational collections, locks users writes, adds application routes
collections and initialises legacy write mode. --seed adds synthetic records.
--app-user creates an application administrator. Remote hosts are rejected.
See README.md for the PowerShell setup sequence."""
import argparse
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=True)
except ImportError:
    pass

STATE_ID = 'v2state00000001'
MARKER = 'talent_migration_sandbox'


def text(name, required=False, unique=False):
    return {'name': name, 'type': 'text', 'required': required, 'unique': unique,
            'options': {'min': None, 'max': None, 'pattern': ''}}


class Pb:
    def __init__(self, url):
        host = urlparse(url).hostname
        if host not in ('127.0.0.1', 'localhost', '::1'):
            raise SystemExit('Refusing %s: this script only touches a local PocketBase.' % url)
        self.url = url.rstrip('/')
        self.token = ''

    def login(self, email, password):
        r = requests.post(self.url + '/api/admins/auth-with-password',
                          json={'identity': email, 'password': password}, timeout=15)
        if r.status_code != 200:
            raise SystemExit('Admin sign-in failed (%s). Create the admin first; see the top of this file.' % r.status_code)
        self.token = r.json()['token']

    def call(self, method, path, body=None, ok=(200, 204)):
        r = requests.request(method, self.url + path, json=body, timeout=60, allow_redirects=False,
                             headers={'Authorization': 'Bearer ' + self.token})
        if r.status_code == 404 and method == 'GET':
            return None
        if r.status_code not in ok:
            raise SystemExit('%s %s -> HTTP %s %s' % (method, path, r.status_code, r.text[:300]))
        return r.json() if r.content else {}

    def collection(self, name):
        return self.call('GET', '/api/collections/' + name)

    def ensure(self, payload):
        if self.collection(payload['name']):
            print('  have', payload['name'])
            return
        self.call('POST', '/api/collections', payload)
        print('  created', payload['name'])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--url', default=os.getenv('POCKETBASE_URL', 'http://127.0.0.1:8095'))
    ap.add_argument('--email', default=os.getenv('PB_ADMIN_EMAIL', ''))
    ap.add_argument('--password', default=os.getenv('PB_ADMIN_PASSWORD', ''))
    ap.add_argument('--app-user', help='email of an app login to create (role admin)')
    ap.add_argument('--app-password', help='password for --app-user (at least 12 characters)')
    ap.add_argument('--seed', action='store_true', help='add one fake company and one fake person')
    args = ap.parse_args()
    if not args.email or not args.password:
        raise SystemExit('Set PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD (or pass --email/--password).')

    pb = Pb(args.url)
    pb.login(args.email, args.password)
    os.environ['POCKETBASE_URL'] = pb.url
    os.environ['PB_ADMIN_EMAIL'] = args.email
    os.environ['PB_ADMIN_PASSWORD'] = args.password
    auth = '@request.auth.id != ""'
    admin = '@request.auth.role = "admin"'

    print('1. people and organisations')
    import sync_to_pb  # only its schema constants are used; its command line is disabled
    people = dict(sync_to_pb.COLLECTION_SCHEMA)
    pb.ensure(people)
    pb.ensure({'name': 'organisations', 'type': 'base',
               'schema': [text('org_id', True, True), text('name', True), text('full_name'), text('country'),
                          text('sector'), text('parent'), text('website'), text('leadership_url')],
               'listRule': auth, 'viewRule': auth, 'createRule': admin, 'updateRule': admin, 'deleteRule': admin})

    print('2. relational collections')
    pb.ensure({'name': MARKER, 'type': 'base', 'schema': [text('purpose')],
               'listRule': None, 'viewRule': None, 'createRule': None, 'updateRule': None, 'deleteRule': None})
    if not pb.call('GET', '/api/collections/%s/records?perPage=1' % MARKER)['items']:
        pb.call('POST', '/api/collections/%s/records' % MARKER, {'purpose': 'relational-shadow-only'})
    from talent_ingest.relational_schema import SandboxClient, migrate
    result = migrate(SandboxClient(pb.url, pb.token), dry_run=False)
    print('  relational collections are in place')

    print('3. users: role field, rules, app login')
    import setup_pb_auth as auth_setup
    users = pb.collection('users')
    auth_setup.ensure_role_field(pb.url, pb.token, users)
    time.sleep(2)  # let PocketBase settle after the schema change

    def retry(step, collection):
        # PocketBase can reject a rule change made right after a schema change; wait and try once more.
        for attempt in (1, 2):
            try:
                return step(pb.url, pb.token, pb.collection(collection))
            except SystemExit:
                if attempt == 2:
                    raise
                time.sleep(2)
    retry(auth_setup.lock_users_rules, 'users')
    retry(auth_setup.set_people_rules, 'people')
    if args.app_user:
        if not args.app_password or len(args.app_password) < 12:
            raise SystemExit('--app-password must be at least 12 characters')
        auth_setup.create_user(pb.url, pb.token, args.app_user, args.app_password, 'admin')

    print('4. role-apply, board-papers, data-sources')
    import migrate_role_apply_schema, migrate_board_papers
    migrate_role_apply_schema.main([])
    migrate_board_papers.main([])
    from talent_ingest import data_sources

    def request(method, path, body=None):
        out = pb.call(method, path, body)
        if out is None:
            raise RuntimeError('404 not found')
        return out
    data_sources.create_collection(request)

    print('5. write mode')
    if not pb.call('GET', '/api/collections/entity_write_state/records?filter=id%3D%22' + STATE_ID + '%22')['items']:
        pb.call('POST', '/api/collections/entity_write_state/records', {'id': STATE_ID, 'mode': 'legacy', 'generation': 1})
        print('  created write state (legacy)')
    else:
        print('  write state exists')

    if args.seed:
        print('6. fake data')
        if not pb.call('GET', '/api/collections/organisations/records?filter=org_id%3D%22ORG00001%22')['items']:
            pb.call('POST', '/api/collections/organisations/records',
                    {'org_id': 'ORG00001', 'name': 'Example Berhad', 'country': 'Malaysia', 'sector': 'Example'})
        if not pb.call('GET', '/api/collections/people/records?filter=slug%3D%22jane-example%22')['items']:
            pb.call('POST', '/api/collections/people/records',
                    {'slug': 'jane-example', 'full_name': 'Jane Example', 'current_primary_role': 'Director',
                     'current_primary_org': 'Example Berhad', 'current_primary_org_id': 'ORG00001'})
        print('  Example Berhad and Jane Example (both fake)')
    print('\nDone. Serve the app with: python -m http.server 8000 --directory public')
    print('Then open http://127.0.0.1:8000/login.html (the app talks to PocketBase on 127.0.0.1:8095).')


if __name__ == '__main__':
    main()
