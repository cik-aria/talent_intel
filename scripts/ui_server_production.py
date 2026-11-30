"""Serve the UI projection API against the configured PocketBase instance.

Binds to loopback. A reverse proxy must forward the expected localhost Host
header. Reads POCKETBASE_URL, PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD from .env
and authenticates at startup. The client token is not renewed automatically."""
import argparse
import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env', override=True)
import requests
from talent_ingest.ui_server_production import ProductionUiApplication, ProductionUiClient
from talent_ingest.ui_server import create_server


def authenticate(url, email, password):
    for endpoint in ('/api/collections/_superusers/auth-with-password', '/api/admins/auth-with-password'):
        r = requests.post(url.rstrip('/') + endpoint, json={'identity': email, 'password': password}, timeout=20)
        if r.status_code == 200:
            return r.json()['token']
    raise SystemExit('PocketBase authentication failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--cache-root', default='var/ui_cache_production')
    parser.add_argument('--jobs-root')
    args = parser.parse_args()
    url = os.getenv('POCKETBASE_URL')
    email = os.getenv('PB_ADMIN_EMAIL')
    password = os.getenv('PB_ADMIN_PASSWORD')
    if not (url and email and password):
        parser.error('POCKETBASE_URL, PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD are required')
    token = authenticate(url, email, password)
    client = ProductionUiClient(url, token)
    server = create_server(client, args.cache_root, port=args.port, jobs_root=args.jobs_root,
                            app_class=ProductionUiApplication)
    print('Production S12 host: http://127.0.0.1:' + str(server.server_port), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
