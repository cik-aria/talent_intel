"""Bounded, sandbox-only source recovery with certified replacement lineage."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from .artifacts import (
    atomic_json,
    check_source_content,
    load_snapshot,
    parse_timestamp,
    validate_url,
)


SCHEMA_VERSION = 1
BINDING_KEYS = {
    "company", "purpose", "discovery_scope", "url", "adapter_version",
}
LIMIT_KEYS = {
    "max_attempts_per_url", "max_discovery_attempts", "max_candidates",
}


class SourceRepairError(RuntimeError):
    """Base error for the bounded repair workflow."""


class TemporarySourceError(SourceRepairError):
    """Injected acquisition/discovery failure that may be retried within limits."""


class PermanentSourceError(SourceRepairError):
    """Injected acquisition/discovery failure that must not be retried."""


class RepairConflict(SourceRepairError):
    """Checkpoint controls or source configuration changed."""


class RepairLockedError(SourceRepairError):
    """Another worker, or a stale crash lock, owns this checkpoint."""


class RepairValidationError(ValueError):
    """Repair controls, callback output, or checkpoint data are invalid."""


class _RepairLock:
    """Persistent O_EXCL lock; a crash requires deliberate operator removal."""

    def __init__(self, lock_path):
        self.path = Path(lock_path)
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(
                str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY
            )
        except FileExistsError as exc:
            raise RepairLockedError(
                "source repair checkpoint is locked; confirm no worker is active "
                "before manually removing the stale lock"
            ) from exc
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"pid": os.getpid()}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self.held = True
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


def _endpoint_lock_path(registry, endpoint_id):
    return (
        Path(registry.root).resolve()
        / ".source-repair"
        / (endpoint_id + ".lock")
    )


def _existing_replacements(registry, endpoint_id):
    records = getattr(registry.client, "records", None)
    if not callable(records):
        raise RepairValidationError(
            "registry client must support deterministic source_registry listing"
        )
    rows = records("source_registry")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RepairValidationError("invalid source_registry listing")
    return sorted(
        (row for row in rows if row.get("replaces") == endpoint_id),
        key=lambda row: row.get("id", ""),
    )


def _checksum(state):
    payload = {key: value for key, value in state.items() if key != "checkpoint_sha256"}
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _timestamp(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise RepairValidationError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _positive_int(value, label):
    if type(value) is not int or value <= 0 or value > 9007199254740991:
        raise RepairValidationError(f"{label} must be a positive JSON-safe integer")
    return value


def _limits(max_attempts_per_url, max_discovery_attempts, max_candidates):
    return {
        "max_attempts_per_url": _positive_int(
            max_attempts_per_url, "max_attempts_per_url"
        ),
        "max_discovery_attempts": _positive_int(
            max_discovery_attempts, "max_discovery_attempts"
        ),
        "max_candidates": _positive_int(max_candidates, "max_candidates"),
    }


def _new_state(endpoint, endpoint_hash, limits, stamp):
    state = {
        "schema_version": SCHEMA_VERSION,
        "kind": "local_source_repair_checkpoint",
        "canonical": False,
        "endpoint_id": endpoint["id"],
        "endpoint_config_hash": endpoint_hash,
        "limits": limits,
        "status": "active",
        "attempts": [],
        "discovery_attempts": [],
        "candidates": [],
        "certified": None,
        "result": None,
        "created_at": stamp,
        "updated_at": stamp,
    }
    state["checkpoint_sha256"] = _checksum(state)
    return state


def _save(path, state, stamp):
    state["updated_at"] = stamp
    state["checkpoint_sha256"] = _checksum(state)
    atomic_json(path, state)


def _load(path, endpoint, endpoint_hash, limits, stamp):
    path = Path(path)
    if not path.exists():
        return _new_state(endpoint, endpoint_hash, limits, stamp)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RepairValidationError("invalid source repair checkpoint") from exc
    required = {
        "schema_version", "kind", "canonical", "endpoint_id",
        "endpoint_config_hash", "limits", "status", "attempts",
        "discovery_attempts", "candidates", "certified", "result",
        "created_at", "updated_at", "checkpoint_sha256",
    }
    if not isinstance(state, dict) or set(state) != required:
        raise RepairValidationError("invalid source repair checkpoint shape")
    if state.get("checkpoint_sha256") != _checksum(state):
        raise RepairValidationError("invalid source repair checkpoint checksum")
    if (
        state.get("schema_version") != SCHEMA_VERSION
        or state.get("kind") != "local_source_repair_checkpoint"
        or state.get("canonical") is not False
    ):
        raise RepairValidationError("invalid source repair checkpoint metadata")
    if (
        state.get("endpoint_id") != endpoint["id"]
        or state.get("endpoint_config_hash") != endpoint_hash
        or state.get("limits") != limits
    ):
        raise RepairConflict("source repair checkpoint binding changed")
    if state.get("status") not in ("active", "recovered", "replaced", "exhausted"):
        raise RepairValidationError("invalid source repair checkpoint status")
    if not all(isinstance(state.get(key), list) for key in (
        "attempts", "discovery_attempts", "candidates"
    )):
        raise RepairValidationError("invalid source repair checkpoint lists")
    try:
        parse_timestamp(state.get("created_at"))
        parse_timestamp(state.get("updated_at"))
    except ValueError as exc:
        raise RepairValidationError("invalid source repair checkpoint timestamp") from exc
    if state["status"] == "active" and state["result"] is not None:
        raise RepairValidationError("active source repair checkpoint has a result")
    if state["status"] != "active" and not isinstance(state["result"], dict):
        raise RepairValidationError("terminal source repair checkpoint lacks a result")
    return state


def _context(endpoint, url, attempt, kind):
    return {
        "kind": kind,
        "endpoint_id": endpoint["id"],
        "company": endpoint["company"],
        "url": url,
        "purpose": endpoint["purpose"],
        "discovery_scope": endpoint.get("discovery_scope", ""),
        "adapter_version": endpoint["adapter_version"],
        "attempt": attempt,
    }


def _validate_manifest(registry, manifest_path, url, now, endpoint):
    path = Path(manifest_path).resolve()
    root = Path(registry.root).resolve()
    if (
        not path.is_relative_to(root)
        or len(path.parents) < 3
        or path.parents[2] != root
    ):
        raise RepairValidationError("acquired manifest is outside the artifact root")
    bundle = load_snapshot(path, now=now)
    company = registry.get("organisations", endpoint["company"])
    if bundle["org_id"] != company.get("org_id"):
        raise RepairValidationError("acquired manifest subject does not match endpoint")
    endpoint_pages = [page for page in bundle["pages"] if page["url"] == url]
    if len(bundle["pages"]) != 1 or len(endpoint_pages) != 1:
        raise RepairValidationError("acquired manifest must contain exactly the requested URL")
    page = endpoint_pages[0]
    check_source_content(page["content"])
    return {
        "url": url,
        "manifest_path": str(path),
        "manifest": bundle,
        "page": page,
    }


def _expected_binding(endpoint, url):
    return {
        "company": endpoint["company"],
        "purpose": endpoint["purpose"],
        "discovery_scope": endpoint.get("discovery_scope", ""),
        "url": url,
        "adapter_version": endpoint["adapter_version"],
    }


def _certify(endpoint, candidate, certify):
    try:
        binding = certify(endpoint, candidate)
    except Exception:
        return None
    if not isinstance(binding, dict) or set(binding) != BINDING_KEYS:
        return None
    if binding != _expected_binding(endpoint, candidate["url"]):
        return None
    return binding


def _attempt_count(state, url):
    return sum(1 for attempt in state["attempts"] if attempt.get("url") == url)


def _url_stopped(state, url):
    return any(
        attempt.get("url") == url
        and attempt.get("outcome") in ("permanent_failure", "rejected")
        for attempt in state["attempts"]
    )


def _try_url(
    registry,
    checkpoint_path,
    state,
    endpoint,
    url,
    kind,
    *,
    now,
    stamp,
    acquire,
    certify,
):
    maximum = state["limits"]["max_attempts_per_url"]
    while _attempt_count(state, url) < maximum and not _url_stopped(state, url):
        attempt_number = _attempt_count(state, url) + 1
        event = {
            "url": url,
            "kind": kind,
            "attempt": attempt_number,
            "outcome": "reserved",
            "recorded_at": stamp,
        }
        state["attempts"].append(event)
        _save(checkpoint_path, state, stamp)
        try:
            manifest_path = acquire(
                _context(endpoint, url, attempt_number, kind)
            )
        except TemporarySourceError:
            event["outcome"] = "temporary_failure"
            _save(checkpoint_path, state, stamp)
            continue
        except PermanentSourceError:
            event["outcome"] = "permanent_failure"
            _save(checkpoint_path, state, stamp)
            return False
        except Exception:
            event["outcome"] = "callback_failure"
            _save(checkpoint_path, state, stamp)
            return False
        try:
            candidate = _validate_manifest(
                registry, manifest_path, url, now, endpoint
            )
        except (OSError, ValueError, RepairValidationError):
            event["outcome"] = "rejected"
            event["reason"] = "invalid_manifest"
            _save(checkpoint_path, state, stamp)
            return False
        binding = _certify(endpoint, candidate, certify)
        if binding is None:
            event["outcome"] = "rejected"
            event["reason"] = "certification_mismatch"
            _save(checkpoint_path, state, stamp)
            return False
        event["outcome"] = "certified"
        state["certified"] = {
            "kind": kind,
            "url": url,
            "manifest_path": candidate["manifest_path"],
            "binding": binding,
        }
        _save(checkpoint_path, state, stamp)
        return True
    return False


def _discover(
    checkpoint_path,
    state,
    endpoint,
    *,
    stamp,
    discover,
):
    maximum = state["limits"]["max_discovery_attempts"]
    while not state["candidates"] and len(state["discovery_attempts"]) < maximum:
        number = len(state["discovery_attempts"]) + 1
        event = {
            "attempt": number,
            "outcome": "reserved",
            "recorded_at": stamp,
        }
        state["discovery_attempts"].append(event)
        _save(checkpoint_path, state, stamp)
        try:
            values = discover(_context(endpoint, endpoint["url"], number, "discovery"))
        except TemporarySourceError:
            event["outcome"] = "temporary_failure"
            _save(checkpoint_path, state, stamp)
            continue
        except PermanentSourceError:
            event["outcome"] = "permanent_failure"
            _save(checkpoint_path, state, stamp)
            return None
        except Exception:
            event["outcome"] = "callback_failure"
            _save(checkpoint_path, state, stamp)
            return None
        if not isinstance(values, list):
            event["outcome"] = "invalid_result"
            _save(checkpoint_path, state, stamp)
            return None
        candidates = []
        try:
            for url in values:
                if not isinstance(url, str) or not url or any(
                    character.isspace() for character in url
                ):
                    raise ValueError("invalid candidate URL")
                validate_url(url)
                if url != endpoint["url"]:
                    candidates.append(url)
        except ValueError:
            event["outcome"] = "invalid_result"
            _save(checkpoint_path, state, stamp)
            return None
        candidates = sorted(set(candidates))
        if len(candidates) > state["limits"]["max_candidates"]:
            event["outcome"] = "candidate_limit_exceeded"
            _save(checkpoint_path, state, stamp)
            return "limit"
        event["outcome"] = "completed"
        state["candidates"] = candidates
        _save(checkpoint_path, state, stamp)
        return "completed"
    return "completed" if state["candidates"] else None


def _finish(registry, checkpoint_path, state, endpoint, stamp, now):
    certified = state["certified"]
    if certified["kind"] == "current":
        source = registry.import_capture(
            endpoint["id"], certified["manifest_path"], now=now
        )
        registry.set_usability(
            endpoint["id"], "usable", "certified current source recovered"
        )
        result = {
            "status": "recovered",
            "endpoint": endpoint["id"],
            "source": source["id"],
        }
    else:
        replacement = registry.register_endpoint(
            company=endpoint["company"],
            url=certified["url"],
            purpose=endpoint["purpose"],
            allowed_facts=list(endpoint["allowed_facts"]),
            adapter_version=endpoint["adapter_version"],
            authority_class=endpoint.get("authority_class", "primary"),
            replaces=endpoint["id"],
            discovery_scope=endpoint.get("discovery_scope", ""),
        )
        source = registry.import_capture(
            replacement["id"], certified["manifest_path"], now=now
        )
        registry.set_usability(
            replacement["id"], "usable", "certified replacement source"
        )
        result = {
            "status": "replaced",
            "endpoint": endpoint["id"],
            "replacement_endpoint": replacement["id"],
            "source": source["id"],
        }
    state["status"] = result["status"]
    state["result"] = result
    _save(checkpoint_path, state, stamp)
    return result


def _exhaust(checkpoint_path, state, endpoint, stamp, reason):
    result = {
        "status": "exhausted",
        "endpoint": endpoint["id"],
        "reason": reason,
    }
    state["status"] = "exhausted"
    state["result"] = result
    _save(checkpoint_path, state, stamp)
    return result


def repair_source(
    registry,
    endpoint_id,
    checkpoint_path,
    *,
    now,
    acquire,
    discover,
    certify,
    max_attempts_per_url=2,
    max_discovery_attempts=1,
    max_candidates=3,
):
    """Repair one needs-repair endpoint within fixed retry and discovery limits."""
    if not all(callable(callback) for callback in (acquire, discover, certify)):
        raise RepairValidationError("acquire, discover, and certify must be callable")
    stamp = _timestamp(now)
    limits = _limits(
        max_attempts_per_url, max_discovery_attempts, max_candidates
    )
    checkpoint_path = Path(checkpoint_path).resolve()
    endpoint = registry.get("source_registry", endpoint_id)
    endpoint_hash = registry.config_hash(endpoint)
    lock_path = _endpoint_lock_path(registry, endpoint_id)
    with _RepairLock(lock_path):
        state = _load(
            checkpoint_path, endpoint, endpoint_hash, limits, stamp
        )
        replacements = _existing_replacements(registry, endpoint_id)
        if len(replacements) > 1:
            raise RepairConflict("source endpoint has multiple replacement lineages")
        if state["status"] != "active":
            if (
                state["status"] == "replaced"
                and (
                    len(replacements) != 1
                    or state["result"].get("replacement_endpoint")
                    != replacements[0].get("id")
                )
            ):
                raise RepairConflict("replacement lineage changed after completion")
            return state["result"]
        if replacements and state["certified"] is None:
            raise RepairConflict(
                "source endpoint already has a replacement from another repair checkpoint"
            )
        if endpoint.get("usability") != "needs_repair" and state["certified"] is None:
            raise RepairValidationError("source endpoint is not marked needs_repair")
        if state["certified"] is not None:
            return _finish(
                registry, checkpoint_path, state, endpoint, stamp, now
            )

        _try_url(
            registry,
            checkpoint_path,
            state,
            endpoint,
            endpoint["url"],
            "current",
            now=now,
            stamp=stamp,
            acquire=acquire,
            certify=certify,
        )
        if state["certified"] is not None:
            return _finish(
                registry, checkpoint_path, state, endpoint, stamp, now
            )

        discovery = _discover(
            checkpoint_path,
            state,
            endpoint,
            stamp=stamp,
            discover=discover,
        )
        if discovery == "limit":
            return _exhaust(
                checkpoint_path,
                state,
                endpoint,
                stamp,
                "discovery_candidate_limit_exceeded",
            )
        for url in state["candidates"]:
            _try_url(
                registry,
                checkpoint_path,
                state,
                endpoint,
                url,
                "candidate",
                now=now,
                stamp=stamp,
                acquire=acquire,
                certify=certify,
            )
            if state["certified"] is not None:
                return _finish(
                    registry, checkpoint_path, state, endpoint, stamp, now
                )
        return _exhaust(
            checkpoint_path, state, endpoint, stamp, "no_certified_source"
        )
