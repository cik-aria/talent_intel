"""Immutable local JSON report generations with an atomic latest pointer."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

SCHEMA_VERSION = 1


def _json_bytes(value):
    try:
        return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                           allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("dataset is not canonical JSON") from exc


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _write_immutable(path, raw):
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("immutable generation collision")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _atomic(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def _read_json(raw, label):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid {label} JSON") from exc


def _validate_baseline(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("baseline fingerprint must be a sha256 string")


def publish_generation(root, *, baseline_fingerprint, datasets):
    root = Path(root).resolve()
    _validate_baseline(baseline_fingerprint)
    if not isinstance(datasets, dict) or not datasets:
        raise ValueError("at least one named dataset is required")
    encoded = {}
    for name, value in datasets.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError("invalid dataset name")
        encoded[name] = _json_bytes(value)
    files = {name: {"path": f"datasets/{name}.json", "sha256": _sha(raw), "bytes": len(raw)}
             for name, raw in sorted(encoded.items())}
    identity = {"schema_version": SCHEMA_VERSION, "kind": "report_cache_generation",
                "baseline_fingerprint": baseline_fingerprint, "files": files}
    generation_id = _sha(_json_bytes(identity))
    manifest = {**identity, "generation_id": generation_id}
    manifest_raw = _json_bytes(manifest)
    generation_root = (root / "generations" / generation_id).resolve()
    if not generation_root.is_relative_to(root):
        raise ValueError("generation path escapes cache root")
    for metadata in files.values():
        target = (generation_root / metadata["path"]).resolve()
        if not target.is_relative_to(generation_root):
            raise ValueError("generation path escapes cache root")
    lock = root / ".publish.lock"
    root.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError as exc:
        raise ValueError("cache publication already in progress") from exc
    try:
        for name, raw in encoded.items():
            target = generation_root / files[name]["path"]
            _write_immutable(target, raw)
        manifest_path = generation_root / "manifest.json"
        _write_immutable(manifest_path, manifest_raw)
        _read_generation(root, manifest_path, expected_baseline=baseline_fingerprint,
                         expected_manifest_sha256=_sha(manifest_raw), expected_generation=generation_id)
        pointer = {"schema_version": SCHEMA_VERSION, "kind": "report_cache_pointer",
                   "generation_id": generation_id,
                   "manifest_path": manifest_path.relative_to(root).as_posix(),
                   "manifest_sha256": _sha(manifest_raw)}
        _atomic(root / "latest.json", _json_bytes(pointer))
        return manifest
    finally:
        lock.unlink(missing_ok=True)


def _read_generation(root, manifest_path, *, expected_baseline=None,
                     expected_manifest_sha256=None, expected_generation=None):
    root, manifest_path = Path(root).resolve(), Path(manifest_path).resolve()
    if not manifest_path.is_relative_to(root): raise ValueError("pointer escapes cache root")
    manifest_raw = manifest_path.read_bytes()
    if expected_manifest_sha256 and _sha(manifest_raw) != expected_manifest_sha256:
        raise ValueError("manifest hash mismatch")
    manifest = _read_json(manifest_raw, "manifest")
    if manifest.get("schema_version") != SCHEMA_VERSION or manifest.get("kind") != "report_cache_generation":
        raise ValueError("unsupported cache manifest")
    generation = manifest.get("generation_id")
    identity = {k: v for k, v in manifest.items() if k != "generation_id"}
    if generation != _sha(_json_bytes(identity)):
        raise ValueError("generation identity mismatch")
    if expected_generation and generation != expected_generation: raise ValueError("pointer generation mismatch")
    if manifest_path != root / "generations" / str(generation) / "manifest.json":
        raise ValueError("manifest generation location mismatch")
    _validate_baseline(manifest.get("baseline_fingerprint"))
    if expected_baseline and manifest["baseline_fingerprint"] != expected_baseline:
        raise ValueError("baseline fingerprint mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files: raise ValueError("generation has no datasets")
    expected_paths, values = set(), {}
    for name, metadata in files.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or not isinstance(metadata, dict):
            raise ValueError("invalid dataset manifest entry")
        expected = f"datasets/{name}.json"
        if metadata.get("path") != expected: raise ValueError("invalid dataset path")
        path = (manifest_path.parent / expected).resolve()
        if not path.is_relative_to(manifest_path.parent): raise ValueError("dataset escapes generation")
        raw = path.read_bytes()
        if _sha(raw) != metadata.get("sha256"): raise ValueError("dataset hash mismatch")
        if len(raw) != metadata.get("bytes"): raise ValueError("dataset size mismatch")
        values[name] = _read_json(raw, "dataset")
        expected_paths.add(path)
    actual_paths = {p.resolve() for p in (manifest_path.parent / "datasets").glob("*.json")}
    if actual_paths != expected_paths: raise ValueError("unexpected dataset file")
    return {"manifest": manifest, "datasets": values}


def read_latest(root, *, expected_baseline=None):
    root = Path(root).resolve()
    pointer_raw = (root / "latest.json").read_bytes()
    pointer = _read_json(pointer_raw, "pointer")
    required = {"schema_version", "kind", "generation_id", "manifest_path", "manifest_sha256"}
    if set(pointer) != required or pointer.get("schema_version") != SCHEMA_VERSION or pointer.get("kind") != "report_cache_pointer":
        raise ValueError("invalid cache pointer")
    generation = pointer.get("generation_id")
    digest = pointer.get("manifest_sha256")
    relative = pointer.get("manifest_path")
    if (not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{64}", generation)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or relative != f"generations/{generation}/manifest.json"):
        raise ValueError("invalid cache pointer")
    manifest_path = (root / relative).resolve()
    if not manifest_path.is_relative_to(root): raise ValueError("pointer escapes cache root")
    return _read_generation(root, manifest_path, expected_baseline=expected_baseline,
                            expected_manifest_sha256=pointer.get("manifest_sha256"),
                            expected_generation=pointer.get("generation_id"))
