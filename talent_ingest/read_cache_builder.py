"""Private bounded acquisition of PocketBase core rows; never publishes a reader pointer.

This is R3's staging slice. A later epoch-aware publisher must validate a stable
canonical read before any staged files become visible to authenticated readers.
"""
import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from .relational_view import ORGANISATION_FIELDS, PERSON_FIELDS, HISTORY_FIELDS

CORE_FIELDS = {
    'organisations': tuple(ORGANISATION_FIELDS),
    'people': tuple(PERSON_FIELDS),
    'person_history': tuple(HISTORY_FIELDS),
}
CONTRACT = 'read-cache-staging:v1'


def _encode(value):
    try:
        return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise ValueError('non-canonical PocketBase row') from exc


def _fetch(client, path, max_page_bytes):
    # SandboxClient and its production counterpart expose an authenticated session.
    # Stream and cap bytes before JSON decoding so a bad response cannot balloon RAM.
    if hasattr(client, 'session') and hasattr(client, 'url'):
        with client.session.get(client.url + path, stream=True, timeout=30,
                                allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError(f'PocketBase page failed: HTTP {response.status_code}')
            if int(response.headers.get('Content-Length') or 0) > max_page_bytes:
                raise ValueError('PocketBase page exceeds byte limit')
            raw = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                raw.extend(chunk)
                if len(raw) > max_page_bytes:
                    raise ValueError('PocketBase page exceeds byte limit')
            try:
                return json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError('invalid PocketBase page JSON') from exc
    result = client.request('GET', path)
    if len(_encode(result)) > max_page_bytes:
        raise ValueError('PocketBase page exceeds byte limit')
    return result


def stage_core_collections(root, client, *, page_size=100, max_shard_bytes=65536,
                           max_row_bytes=16384, max_page_bytes=None):
    """Stage allowlisted, hashed JSONL shards outside the public UI tree.

    This does not establish a consistent snapshot and does not publish latest.json.
    Old writers currently lack an enforced read epoch. Consumers must not serve this
    staging output until an epoch-aware verifier/publisher is implemented.
    """
    if not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise ValueError('page_size must be 1..100')
    if not isinstance(max_row_bytes, int) or max_row_bytes < 32:
        raise ValueError('invalid row byte limit')
    if not isinstance(max_shard_bytes, int) or max_shard_bytes < max_row_bytes:
        raise ValueError('shard byte limit must cover one row')
    if max_page_bytes is None:
        max_page_bytes = page_size * max_row_bytes + 16384
    if not isinstance(max_page_bytes, int) or max_page_bytes < max_row_bytes:
        raise ValueError('invalid page byte limit')
    root = Path(root).resolve()
    if 'public' in root.parts:
        raise ValueError('read cache must remain outside public assets')
    staging_parent = root / 'staging'
    staging_parent.mkdir(parents=True, exist_ok=True)
    if not staging_parent.resolve().is_relative_to(root):
        raise ValueError('staging path escapes private cache')
    stage = Path(tempfile.mkdtemp(prefix='core-', dir=staging_parent)).resolve()
    if not stage.is_relative_to(staging_parent.resolve()):
        raise ValueError('staging path escapes private cache')
    counts, files = {}, {}
    try:
        for collection, fields in CORE_FIELDS.items():
            allowed = set(fields) | {'id'}
            last_id = ''
            shard_number, shard_size, shard_count = 0, 0, 0
            stream, digest = None, None
            count, page, expected_total = 0, 1, None
            try:
                while True:
                    query = urlencode({'perPage': page_size, 'page': page, 'sort': 'id',
                                       'fields': ','.join(sorted(allowed))})
                    path = f'/api/collections/{collection}/records?{query}'
                    result = _fetch(client, path, max_page_bytes)
                    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
                        raise ValueError('invalid PocketBase page')
                    items = result['items']
                    total = result.get('totalItems')
                    pages = result.get('totalPages')
                    empty_collection = (page == 1 and total == 0 and pages == 0
                                        and not items)
                    if (type(total) is not int or total < 0 or type(pages) is not int
                            or (pages < 1 and not empty_collection)):
                        raise ValueError('invalid PocketBase page totals')
                    if expected_total is None:
                        expected_total = total
                    elif total != expected_total:
                        raise ValueError('PocketBase population changed during staging')
                    if (len(items) > page_size or (page > pages and not empty_collection)
                            or (page < pages and not items)):
                        raise ValueError('incomplete PocketBase page')
                    for row in items:
                        if not isinstance(row, dict) or set(row) - allowed:
                            raise ValueError('unexpected fields in PocketBase projection')
                        identifier = row.get('id')
                        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier):
                            raise ValueError('invalid PocketBase record id')
                        if identifier <= last_id:
                            raise ValueError('non-monotonic PocketBase ids')
                        last_id = identifier
                        raw = _encode(row)
                        if len(raw) > max_row_bytes:
                            raise ValueError('row exceeds byte limit')
                        if stream is None or shard_size + len(raw) > max_shard_bytes:
                            if stream is not None:
                                stream.flush(); os.fsync(stream.fileno()); stream.close()
                                relative = f'{collection}/{shard_number:06}.jsonl'
                                files[relative] = {'sha256': digest.hexdigest(),
                                                   'bytes': shard_size, 'rows': shard_count}
                            shard_number += 1
                            target = stage / collection / f'{shard_number:06}.jsonl'
                            target.parent.mkdir(parents=True, exist_ok=True)
                            stream = target.open('xb')
                            digest = hashlib.sha256()
                            shard_size = shard_count = 0
                        stream.write(raw)
                        digest.update(raw)
                        shard_size += len(raw)
                        shard_count += 1
                        count += 1
                    if page >= pages:
                        break
                    page += 1
                if count != expected_total:
                    raise ValueError('incomplete PocketBase collection')
            finally:
                if stream is not None and not stream.closed:
                    stream.flush(); os.fsync(stream.fileno()); stream.close()
            if shard_number:
                relative = f'{collection}/{shard_number:06}.jsonl'
                files[relative] = {'sha256': digest.hexdigest(),
                                   'bytes': shard_size, 'rows': shard_count}
            counts[collection] = count
        manifest = {'contract': CONTRACT, 'status': 'staged_unverified',
                    'authority': 'pocketbase',
                    'created_at': datetime.now(timezone.utc).isoformat(),
                    'counts': counts, 'files': files}
        raw = _encode(manifest)
        with (stage / 'manifest.json').open('xb') as output:
            output.write(raw); output.flush(); os.fsync(output.fileno())
        return {'path': stage, **manifest}
    except BaseException:
        if stage.is_relative_to(staging_parent.resolve()):
            shutil.rmtree(stage)
        raise


def verify_staged_core(root, stage, *, max_manifest_bytes=1048576,
                       max_shard_bytes=65536, max_row_bytes=16384,
                       max_total_bytes=536870912, max_files=10000):
    """Re-read an allowlisted private core stage; return no public pointer.

    Hashes and counts are checked against on-disk bytes. The manifest is not a
    signature or a consistent-snapshot proof; source epoch/authority is separate.
    """
    root = Path(root).resolve()
    if 'public' in root.parts:
        raise ValueError('read cache must remain outside public assets')
    staging = root / 'staging'
    stage = Path(stage)
    if (stage.is_symlink() or not stage.is_dir() or
            not stage.resolve().is_relative_to(staging.resolve()) or
            not staging.resolve().is_relative_to(root)):
        raise ValueError('staging path escapes private cache')
    stage = stage.resolve()
    manifest_path = stage / 'manifest.json'
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError('missing staged manifest')
    if manifest_path.stat().st_size > max_manifest_bytes:
        raise ValueError('staged manifest exceeds byte limit')
    try:
        raw_manifest = manifest_path.read_bytes()
        manifest = json.loads(raw_manifest)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError('invalid staged manifest') from exc
    if (not isinstance(manifest, dict) or
            set(manifest) != {'contract', 'status', 'authority', 'created_at', 'counts', 'files'} or
            manifest['contract'] != CONTRACT or manifest['status'] != 'staged_unverified' or
            manifest['authority'] != 'pocketbase' or not isinstance(manifest['created_at'], str)):
        raise ValueError('invalid staged manifest contract')
    counts, files = manifest['counts'], manifest['files']
    if (not isinstance(counts, dict) or set(counts) != set(CORE_FIELDS) or
            any(type(value) is not int or value < 0 for value in counts.values()) or
            not isinstance(files, dict) or len(files) > max_files):
        raise ValueError('invalid staged manifest inventory')
    total_bytes = 0
    for relative, metadata in files.items():
        if (not isinstance(relative, str) or
                not any(re.fullmatch(re.escape(name) + r'/[0-9]{6}\.jsonl', relative)
                        for name in CORE_FIELDS) or
                not isinstance(metadata, dict) or set(metadata) != {'sha256', 'bytes', 'rows'} or
                not isinstance(metadata['sha256'], str) or
                not re.fullmatch(r'[a-f0-9]{64}', metadata['sha256']) or
                type(metadata['bytes']) is not int or not 0 < metadata['bytes'] <= max_shard_bytes or
                type(metadata['rows']) is not int or metadata['rows'] < 1):
            raise ValueError('invalid staged shard inventory')
        total_bytes += metadata['bytes']
        if total_bytes > max_total_bytes:
            raise ValueError('staged files exceed byte limit')
    expected_paths = set(files) | {'manifest.json'}
    for item in stage.rglob('*'):
        relative = item.relative_to(stage).as_posix()
        if (item.is_symlink() or not item.resolve().is_relative_to(stage) or
                (item.is_file() and relative not in expected_paths) or
                (item.is_dir() and relative not in CORE_FIELDS) or
                (not item.is_file() and not item.is_dir())):
            raise ValueError('unexpected staged file or path')
    identities = {'organisations': set(), 'people': set()}
    verified_counts = {}
    for collection, allowed_fields in CORE_FIELDS.items():
        paths = sorted(k for k in files if k.startswith(collection + '/'))
        if paths != [f'{collection}/{index:06}.jsonl' for index in range(1, len(paths) + 1)]:
            raise ValueError('missing or unordered staged shard')
        last_id = ''
        count = 0
        for relative in paths:
            path = stage / relative
            if (path.is_symlink() or path.parent.is_symlink() or not path.is_file() or
                    not path.resolve().is_relative_to(stage)):
                raise ValueError('missing shard or escaped path')
            metadata = files[relative]
            if path.stat().st_size != metadata['bytes']:
                raise ValueError('shard checksum or size mismatch')
            # One capped read binds parsed rows to the exact bytes we hash.
            with path.open('rb') as source:
                raw = source.read(max_shard_bytes + 1)
            if len(raw) != metadata['bytes'] or hashlib.sha256(raw).hexdigest() != metadata['sha256']:
                raise ValueError('shard checksum mismatch')
            shard_rows = 0
            for line in raw.splitlines(keepends=True):
                if len(line) > max_row_bytes or not line.endswith(b'\n'):
                    raise ValueError('invalid staged row size or newline')
                try:
                    row = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError('invalid staged row JSON') from exc
                if not isinstance(row, dict) or set(row) - set(allowed_fields) - {'id'}:
                    raise ValueError('unexpected fields in staged row')
                identifier = row.get('id')
                if (not isinstance(identifier, str) or
                        not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier) or
                        identifier <= last_id):
                    raise ValueError('duplicate or unordered staged ID')
                if _encode(row) != line:
                    raise ValueError('noncanonical staged row')
                last_id = identifier
                if collection in identities:
                    identities[collection].add(identifier)
                else:
                    person, company = row.get('person'), row.get('company', '')
                    if not isinstance(person, str) or person not in identities['people']:
                        raise ValueError('dangling person in staged history')
                    if not isinstance(company, str) or (company and company not in identities['organisations']):
                        raise ValueError('dangling company in staged history')
                shard_rows += 1
                count += 1
            if shard_rows != metadata['rows']:
                raise ValueError('staged shard row count mismatch')
        if count != counts[collection]:
            raise ValueError('staged collection row count mismatch')
        verified_counts[collection] = count
    return {'status': 'verified_unpublished', 'authority': 'pocketbase',
            'contract': CONTRACT, 'counts': verified_counts,
            'manifest_sha256': hashlib.sha256(raw_manifest).hexdigest(),
            'shards': len(files), 'bytes': total_bytes}
