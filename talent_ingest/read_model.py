"""Acquire versioned PocketBase snapshots and publish report generations.

Acquisition and publication are separate so local publication can be retried
from the same snapshot. The supplied client provides collection() and records().

Remote upload uses a caller-supplied storage adapter. Files are validated
before upload and on the remote side, then the latest pointer switches after
the complete generation is available. This module supplies no remote service
configuration."""
import json
import re
from pathlib import Path

from . import cache_generation
from .relational_view import AUTHORITY, COLLECTIONS, PROJECTION_VERSION, build_relational_view

# Bumped whenever the fields this acquisition step relies on change. A PocketBase
# instance whose relational collections do not expose these fields is a schema version
# this code does not understand, and acquisition must fail closed rather than silently
# produce a wrong/partial projection.
SCHEMA_ACQUISITION_VERSION = "relational-read-model-acquisition:v1"
SUPPORTED_SCHEMA_ACQUISITION_VERSIONS = {SCHEMA_ACQUISITION_VERSION}

# Required schema fields for this acquisition version. The additive migration
# supplies revision and manual-edit fields; projections require the join/status fields.
REQUIRED_COLLECTION_FIELDS = {
    "organisations": {"revision", "is_manually_edited", "org_id", "parent_company"},
    "people": {"revision", "is_manually_edited"},
    "person_history": {
        "revision", "is_manually_edited", "person", "company",
        "appointment_status", "verification_status",
    },
}


def _collection_fields(client, name):
    meta = client.collection(name)
    if not isinstance(meta, dict) or not isinstance(meta.get("schema"), list):
        raise ValueError(f"required relational collection missing or unreadable: {name}")
    return {field.get("name") for field in meta["schema"]}


def _acquire_collections(client, required_fields, version):
    """Shared schema-validate -> read -> verifying re-read for any canonical collection set.

    `required_fields` maps collection name to the field names that caller's acquisition
    version relies on; it is per-call rather than a module constant because the same
    collection is read for different purposes with different requirements (``organisations``
    needs relation/status columns for the report projection but scan-scope columns for the
    update-run population). Fails closed before reading any record when a collection is
    missing or does not expose those fields, and fails closed when PocketBase changes
    between the initial read and the verifying re-read.

    Rows are returned exactly as PocketBase supplied them, including its ``collectionId``/
    ``created``/``updated`` envelope: dropping fields here would silently define a second,
    narrower notion of a canonical row, and every consumer so far validates the fields it
    actually needs.
    """
    observed_fields = {}
    for name in required_fields:
        fields = _collection_fields(client, name)
        missing = required_fields[name] - fields
        if missing:
            raise ValueError(
                "unsupported PocketBase schema for " + name + ": missing " +
                ", ".join(sorted(missing)) + "; acquisition " + version +
                " does not understand this schema version"
            )
        observed_fields[name] = sorted(fields)
    collections = {name: client.records(name) for name in required_fields}
    for name in required_fields:
        if client.records(name) != collections[name]:
            raise ValueError("PocketBase canonical collections changed during acquisition; retry")
    return collections, observed_fields


def acquire_snapshot(client):
    """Read organisations/people/person_history from PocketBase into an explicit,
    schema-versioned relational-v2 snapshot.

    Returns a dict with ``schema_acquisition_version``, ``observed_collection_fields``
    (the field names actually seen on each collection, for evidence/debugging), and
    ``snapshot`` â€” exactly the ``{"authority", "organisations", "people",
    "person_history"}`` shape ``relational_view.build_relational_view`` requires.

    Fails closed before reading any record if a collection is missing or does not
    expose the fields this acquisition version understands (see
    ``REQUIRED_COLLECTION_FIELDS``), and fails closed if PocketBase changes between the
    initial read and a verifying re-read of each collection.
    """
    collections, observed_fields = _acquire_collections(
        client, REQUIRED_COLLECTION_FIELDS, SCHEMA_ACQUISITION_VERSION)
    snapshot = {"authority": AUTHORITY, **collections}
    return {
        "schema_acquisition_version": SCHEMA_ACQUISITION_VERSION,
        "observed_collection_fields": observed_fields,
        "snapshot": snapshot,
    }


# update runner's "PocketBase selects the population" step. These are the fields update_plan.plan_update
# actually reads, checked against the live schema before any record is read: organisations
# (scan scope), coverage_memberships/coverage_groups (which cohorts are selected and active)
# and source_registry (which endpoints are usable). Deliberately a different required-field set
# from REQUIRED_COLLECTION_FIELDS above, which serves the report projection.
POPULATION_ACQUISITION_VERSION = "update-run-population-acquisition:v1"
SUPPORTED_POPULATION_ACQUISITION_VERSIONS = {POPULATION_ACQUISITION_VERSION}
POPULATION_REQUIRED_FIELDS = {
    "organisations": {"org_id", "scan_enabled"},
    "coverage_memberships": {"company", "group_key", "status", "effective_from", "effective_to"},
    "coverage_groups": {"group_key", "selected"},
    "source_registry": {"company", "url", "purpose", "adapter_version", "usability"},
}


def acquire_population(client):
    """Read the canonical scan population PocketBase defines, for update_plan.plan_update.

    PocketBase selects the population; a caller's batch IDs may only narrow it afterwards
    (see update_plan.plan_update's ``batch_ids``). Returns ``population_acquisition_version``,
    ``observed_collection_fields`` and ``collections`` â€” the four row lists plan_update takes,
    unmodified. Performs no writes and no network access beyond the supplied client.
    """
    collections, observed_fields = _acquire_collections(
        client, POPULATION_REQUIRED_FIELDS, POPULATION_ACQUISITION_VERSION)
    return {
        "population_acquisition_version": POPULATION_ACQUISITION_VERSION,
        "observed_collection_fields": observed_fields,
        "collections": collections,
    }


def publish_view(root, acquired):
    """Publish one report generation from an already-acquired snapshot.

    Performs no PocketBase access, so a failed local publish attempt (cache_generation
    raising on a disk/lock/corruption problem) can be retried by calling this again with
    the same ``acquired`` value â€” no re-acquisition, no second scrape. Reuses
    ``cache_generation.publish_generation`` as-is for atomicity/hash validation/pointer
    switching; this function only shapes the datasets it is given.
    """
    version = acquired.get("schema_acquisition_version")
    if version not in SUPPORTED_SCHEMA_ACQUISITION_VERSIONS:
        raise ValueError(f"unsupported acquisition version: {version}")
    view = build_relational_view(acquired["snapshot"])
    datasets = dict(view["datasets"])
    datasets["meta"] = {
        "projection_version": view["projection_version"],
        "authority": view["authority"],
        "schema_acquisition_version": acquired["schema_acquisition_version"],
        "observed_collection_fields": acquired["observed_collection_fields"],
    }
    manifest = cache_generation.publish_generation(
        root, baseline_fingerprint=view["baseline_fingerprint"], datasets=datasets)
    return {"manifest": manifest, "baseline_fingerprint": view["baseline_fingerprint"]}


def acquire_and_publish(root, client):
    """Convenience composition of ``acquire_snapshot`` then ``publish_view`` for the
    common case where a caller does not need to separate or retry the two steps."""
    return publish_view(root, acquire_snapshot(client))


def read_compatible(root, *, expected_baseline=None):
    """Read the latest generation only when its acquisition and projection
    versions are supported by this reader."""
    result = cache_generation.read_latest(root, expected_baseline=expected_baseline)
    meta = result["datasets"].get("meta")
    if not isinstance(meta, dict):
        raise ValueError("generation has no acquisition/projection metadata")
    if meta.get("projection_version") != PROJECTION_VERSION:
        raise ValueError(
            "incompatible report generation: projection_version " +
            str(meta.get("projection_version")) + " is not " + PROJECTION_VERSION
        )
    if meta.get("schema_acquisition_version") not in SUPPORTED_SCHEMA_ACQUISITION_VERSIONS:
        raise ValueError(
            "incompatible report generation: schema_acquisition_version " +
            str(meta.get("schema_acquisition_version")) + " is not supported"
        )
    return result


REMOTE_POINTER_KIND = "report_remote_pointer"


def _put_verified(remote, path, raw, expected_sha256, label):
    """Upload one blob only if the remote does not already hold matching content, then
    confirm the remote actually has it before returning. Content-addressed skip-if-present
    makes retrying the same generation idempotent; the post-upload read-back means a
    ``remote.put`` that silently drops or corrupts data cannot pass as a success."""
    existing = remote.get(path)
    if existing is None or cache_generation._sha(existing) != expected_sha256:
        remote.put(path, raw)
        existing = remote.get(path)
    if existing is None or cache_generation._sha(existing) != expected_sha256:
        raise ValueError("remote upload did not verify for " + label)


def upload_generation(root, generation_id, remote, *, expected_baseline=None):
    """Upload a validated generation and switch the remote latest pointer.
    
    The remote adapter provides get(path), put(path, bytes), read_pointer() and
    atomic write_pointer(bytes). Reads return bytes or None. Files are checked
    locally and remotely before the pointer changes. Retrying a generation reuses
    matching files and does not require another PocketBase read."""
    if not re.fullmatch(r"[a-f0-9]{64}", str(generation_id)):
        raise ValueError("generation_id must be a sha256 string")
    root = Path(root).resolve()
    manifest_path = root / "generations" / generation_id / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("local generation not found: " + generation_id)
    local = cache_generation._read_generation(
        root, manifest_path, expected_baseline=expected_baseline, expected_generation=generation_id)
    manifest = local["manifest"]
    uploaded = []
    for name in sorted(manifest["files"]):
        metadata = manifest["files"][name]
        raw = (manifest_path.parent / metadata["path"]).read_bytes()
        if cache_generation._sha(raw) != metadata["sha256"] or len(raw) != metadata["bytes"]:
            raise ValueError("local dataset changed since publication, refusing upload: " + name)
        relative = f"generations/{generation_id}/{metadata['path']}"
        _put_verified(remote, relative, raw, metadata["sha256"], name)
        uploaded.append(name)
    manifest_raw = manifest_path.read_bytes()
    manifest_sha = cache_generation._sha(manifest_raw)
    manifest_relative = f"generations/{generation_id}/manifest.json"
    _put_verified(remote, manifest_relative, manifest_raw, manifest_sha, "manifest")
    pointer = {
        "schema_version": cache_generation.SCHEMA_VERSION, "kind": REMOTE_POINTER_KIND,
        "generation_id": generation_id, "manifest_path": manifest_relative,
        "manifest_sha256": manifest_sha,
    }
    remote.write_pointer(cache_generation._json_bytes(pointer))
    return {"generation_id": generation_id, "uploaded_files": uploaded, "pointer": pointer}


def read_remote_latest(remote, *, expected_baseline=None):
    """Read the remote's current pointer and verify it names a fully present,
    hash-matching generation â€” mirrors ``cache_generation.read_latest``'s validate-on-read
    discipline, now applied to the remote target, so a reader can never be handed a
    partially uploaded or tampered generation."""
    pointer_raw = remote.read_pointer()
    if pointer_raw is None:
        raise ValueError("remote has no published generation")
    pointer = json.loads(pointer_raw.decode("utf-8"))
    required = {"schema_version", "kind", "generation_id", "manifest_path", "manifest_sha256"}
    if (set(pointer) != required or pointer.get("schema_version") != cache_generation.SCHEMA_VERSION
            or pointer.get("kind") != REMOTE_POINTER_KIND):
        raise ValueError("invalid remote pointer")
    generation_id = pointer.get("generation_id")
    manifest_relative = pointer.get("manifest_path")
    if (not isinstance(generation_id, str) or not re.fullmatch(r"[a-f0-9]{64}", generation_id)
            or manifest_relative != f"generations/{generation_id}/manifest.json"):
        raise ValueError("invalid remote pointer")
    manifest_raw = remote.get(manifest_relative)
    if manifest_raw is None or cache_generation._sha(manifest_raw) != pointer["manifest_sha256"]:
        raise ValueError("remote manifest missing or hash mismatch")
    manifest = json.loads(manifest_raw.decode("utf-8"))
    if (manifest.get("schema_version") != cache_generation.SCHEMA_VERSION
            or manifest.get("kind") != "report_cache_generation" or manifest.get("generation_id") != generation_id):
        raise ValueError("invalid remote manifest")
    if expected_baseline is not None and manifest.get("baseline_fingerprint") != expected_baseline:
        raise ValueError("remote baseline fingerprint mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("remote manifest has no datasets")
    datasets = {}
    for name, metadata in files.items():
        relative = f"generations/{generation_id}/{metadata.get('path')}"
        raw = remote.get(relative)
        if raw is None or cache_generation._sha(raw) != metadata.get("sha256"):
            raise ValueError("remote dataset missing or hash mismatch: " + name)
        datasets[name] = json.loads(raw.decode("utf-8"))
    return {"manifest": manifest, "datasets": datasets}


def publish_and_upload(root, client, remote):
    """Convenience composition: acquire from PocketBase, publish locally, then upload the
    resulting generation to ``remote``. To retry only the upload step after a failure,
    call ``upload_generation`` directly with the same ``generation_id`` instead of calling
    this again â€” that avoids a second PocketBase acquisition entirely."""
    published = acquire_and_publish(root, client)
    upload = upload_generation(
        root, published["manifest"]["generation_id"], remote,
        expected_baseline=published["baseline_fingerprint"])
    return {**published, "remote": upload}
