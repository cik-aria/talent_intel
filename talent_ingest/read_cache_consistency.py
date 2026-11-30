"""Read-only frozen-state boundary around private core cache staging.

The result is a verified disposable stage, never a published generation. Its
epoch proof is useful only when every relevant PocketBase writer participates
in the atomic read_epoch contract.
"""

from .read_cache_builder import stage_core_collections, verify_staged_core
from .source_registry import path_for


STATE_ID = 'v2state00000001'
STATE_PATH = path_for('entity_write_state', STATE_ID)


def _frozen_state(client):
    state = client.request('GET', STATE_PATH)
    if not isinstance(state, dict) or state.get('id') != STATE_ID:
        raise ValueError('missing or invalid entity_write_state')
    if state.get('mode') != 'frozen':
        raise ValueError('entity_write_state must be frozen')
    generation, epoch = state.get('generation'), state.get('read_epoch')
    if (type(generation) is not int or generation < 0 or
            type(epoch) is not int or epoch < 0):
        raise ValueError('missing or invalid entity_write_state generation/read_epoch')
    return {'mode': 'frozen', 'generation': generation, 'read_epoch': epoch}


def stage_verified_core(root, client, **stage_options):
    """Stage and verify core rows while explicit PB frozen state stays stable.

    Fetch the singleton state from PocketBase on both sides of staging and disk
    verification. A missing field, mode change, generation change or epoch change
    fails closed. The returned path remains under private staging; this function
    never switches latest.json or asserts a production-wide snapshot.
    """
    before = _frozen_state(client)
    staged = stage_core_collections(root, client, **stage_options)
    verify_options = {key: stage_options[key]
                      for key in ('max_shard_bytes', 'max_row_bytes')
                      if key in stage_options}
    verified = verify_staged_core(root, staged['path'], **verify_options)
    after = _frozen_state(client)
    if before != after:
        raise ValueError('entity_write_state changed during staging')
    return {**verified, 'path': staged['path'], 'source_state': before}
