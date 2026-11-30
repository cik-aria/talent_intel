import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from talent_ingest import migration
from talent_ingest.pocketbase import checksum
from test_relational_inventory import fixture


class RelationalBackfillTests(unittest.TestCase):
    def api(self):
        self.assertTrue(hasattr(migration, 'backfill'), 'Shadow backfill is not implemented')
        return migration

    def test_tampered_manifest_never_contacts_database(self):
        api = self.api(); manifest = api.build_manifest(fixture())
        manifest['histories'][0]['role_title'] = 'tampered'
        client = Mock(spec=['assert_sandbox'])
        with self.assertRaisesRegex(ValueError, 'checksum'): api.backfill(client, manifest, fixture())
        client.assert_sandbox.assert_not_called()

    def test_changed_snapshot_cannot_reuse_manifest(self):
        api = self.api(); snapshot = fixture(); manifest = api.build_manifest(snapshot)
        snapshot['collections']['people'][0]['roles'].reverse()
        snapshot['collections']['people'][0]['roles'][0]['role_title'] = 'new'
        snapshot['sha256'] = checksum({k:v for k,v in snapshot.items() if k != 'sha256'})
        with self.assertRaises(ValueError): api.backfill(Mock(), manifest, snapshot)

    def test_bundle_refuses_to_overwrite_existing_identity(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as directory:
            original = fixture(); api.save_bundle(original, directory)
            original['collections']['people'][0]['roles'].append({})
            original['sha256'] = checksum({k:v for k,v in original.items() if k != 'sha256'})
            with self.assertRaises(ValueError): api.save_bundle(original, directory)


if __name__ == '__main__': unittest.main()
