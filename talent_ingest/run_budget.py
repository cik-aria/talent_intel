"""Durable, local-only reservations for bounded provider runs.

A reused reservation is a receipt for previously reserved spend.  It never
authorizes repeating a network or paid request.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import time

from .artifacts import atomic_json, parse_timestamp, utc_now


DIMENSIONS = ("calls", "pages", "tokens", "currency")
MODES = ("offline-audit", "verify", "update")
ACCESSES = ("local", "network", "paid")
SCHEMA_VERSION = 1
MAX_SAFE_INTEGER = 2 ** 53 - 1
STATE_KEYS = {
    "schema_version", "kind", "canonical", "mode", "limits", "spent",
    "reservations", "created_at", "updated_at", "checkpoint_sha256",
}
RESERVATION_KEYS = {
    "request_key", "cost", "access", "cost_fingerprint", "reserved_at",
}


class BudgetValidationError(ValueError):
    """Budget input or persisted checkpoint is invalid."""


class BudgetConflict(RuntimeError):
    """A request key, mode, or limit conflicts with durable state."""


class BudgetExceeded(RuntimeError):
    """A reservation would exceed one or more configured limits."""


class BudgetLockError(RuntimeError):
    """The local checkpoint lock could not be acquired."""


def _amounts(value, label, *, allow_zero=True):
    if not isinstance(value, dict) or set(value) != set(DIMENSIONS):
        raise BudgetValidationError(
            f"{label} must contain exactly: {', '.join(DIMENSIONS)}"
        )
    result = {}
    for name in DIMENSIONS:
        amount = value[name]
        if type(amount) is not int or amount < 0 or amount > MAX_SAFE_INTEGER:
            raise BudgetValidationError(
                f"{label}.{name} must be a non-negative JSON-safe integer"
            )
        result[name] = amount
    if not allow_zero and not any(result.values()):
        raise BudgetValidationError(f"{label} cannot be all zero")
    return result


def _fingerprint(cost, access):
    encoded = json.dumps(
        {"access": access, "cost": cost},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _state_checksum(state):
    """Checksum canonical checkpoint JSON, excluding the checksum field itself."""
    payload = {key: value for key, value in state.items() if key != "checkpoint_sha256"}
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class _ExclusiveFileLock:
    """Advisory one-byte lock released by the OS when its process exits."""

    def __init__(self, path, timeout=30.0):
        self.path = Path(path)
        self.timeout = timeout
        self.stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        self.stream.seek(0, os.SEEK_END)
        if self.stream.tell() == 0:
            self.stream.write(b"\0")
            self.stream.flush()
            os.fsync(self.stream.fileno())
        deadline = time.monotonic() + self.timeout
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    self.stream.seek(0)
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        self.stream.close()
                        self.stream = None
                        raise BudgetLockError("timed out acquiring budget checkpoint lock") from exc
                    time.sleep(0.01)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        self.stream.close()
                        self.stream = None
                        raise BudgetLockError("timed out acquiring budget checkpoint lock") from exc
                    time.sleep(0.01)
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.stream is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


class BudgetLedger:
    """Reserve bounded integer-unit spend in a non-canonical JSON checkpoint."""

    def __init__(self, path, mode, limits=None):
        self.path = Path(path)
        self.lock_path = Path(str(self.path) + ".lock")
        if mode not in MODES:
            raise BudgetValidationError(f"mode must be one of: {', '.join(MODES)}")
        self.mode = mode
        if mode == "update" and limits is None:
            raise BudgetValidationError("update mode requires explicit budget limits")
        if limits is None:
            limits = {name: 0 for name in DIMENSIONS}
        self.limits = _amounts(limits, "limits")
        if mode != "update" and any(self.limits.values()):
            raise BudgetValidationError(f"{mode} mode requires zero budget limits")

    def _new_state(self):
        timestamp = utc_now()
        state = {
            "schema_version": SCHEMA_VERSION,
            "kind": "local_run_budget_checkpoint",
            "canonical": False,
            "mode": self.mode,
            "limits": dict(self.limits),
            "spent": {name: 0 for name in DIMENSIONS},
            "reservations": {},
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        state["checkpoint_sha256"] = _state_checksum(state)
        return state

    def _load(self):
        if not self.path.exists():
            return self._new_state()
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BudgetValidationError("invalid budget checkpoint") from exc
        self._validate_state(state)
        return state

    def _validate_state(self, state):
        if not isinstance(state, dict):
            raise BudgetValidationError("invalid budget checkpoint")
        if set(state) != STATE_KEYS:
            raise BudgetValidationError("invalid budget checkpoint shape")
        if state.get("checkpoint_sha256") != _state_checksum(state):
            raise BudgetValidationError("invalid budget checkpoint checksum")
        if (
            state.get("schema_version") != SCHEMA_VERSION
            or state.get("kind") != "local_run_budget_checkpoint"
            or state.get("canonical") is not False
        ):
            raise BudgetValidationError("invalid budget checkpoint metadata")
        stored_mode = state.get("mode")
        try:
            stored_limits = _amounts(state.get("limits"), "checkpoint limits")
            stored_spent = _amounts(state.get("spent"), "checkpoint spent")
        except BudgetValidationError as exc:
            raise BudgetValidationError("invalid budget checkpoint amounts") from exc
        if stored_mode != self.mode or stored_limits != self.limits:
            raise BudgetConflict("checkpoint mode or limits conflict with requested budget")
        reservations = state.get("reservations")
        if not isinstance(reservations, dict):
            raise BudgetValidationError("invalid budget checkpoint reservations")
        calculated = {name: 0 for name in DIMENSIONS}
        for key, reservation in reservations.items():
            if (
                not isinstance(key, str)
                or not key
                or not isinstance(reservation, dict)
                or set(reservation) != RESERVATION_KEYS
            ):
                raise BudgetValidationError("invalid budget checkpoint reservation shape")
            if reservation.get("request_key") != key:
                raise BudgetValidationError("invalid budget checkpoint request key")
            access = reservation.get("access")
            if access not in ACCESSES:
                raise BudgetValidationError("invalid budget checkpoint access")
            try:
                cost = _amounts(
                    reservation.get("cost"), "checkpoint reservation cost", allow_zero=False
                )
            except BudgetValidationError as exc:
                raise BudgetValidationError("invalid budget checkpoint cost") from exc
            if reservation.get("cost_fingerprint") != _fingerprint(cost, access):
                raise BudgetValidationError("invalid budget checkpoint fingerprint")
            try:
                parse_timestamp(reservation.get("reserved_at"))
            except ValueError as exc:
                raise BudgetValidationError("invalid budget checkpoint timestamp") from exc
            for name in DIMENSIONS:
                calculated[name] += cost[name]
        if calculated != stored_spent:
            raise BudgetValidationError("budget checkpoint spend does not match reservations")
        if any(stored_spent[name] > stored_limits[name] for name in DIMENSIONS):
            raise BudgetValidationError("budget checkpoint spend exceeds limits")
        try:
            parse_timestamp(state.get("created_at"))
            parse_timestamp(state.get("updated_at"))
        except ValueError as exc:
            raise BudgetValidationError("invalid budget checkpoint timestamp") from exc

    @staticmethod
    def _result(state, reservation, reused):
        remaining = {
            name: state["limits"][name] - state["spent"][name] for name in DIMENSIONS
        }
        return {
            "reused": reused,
            "dispatch_authorized": not reused,
            "reservation": deepcopy(reservation),
            "spent": dict(state["spent"]),
            "remaining": remaining,
        }

    def reserve(self, request_key, cost, *, access):
        if not isinstance(request_key, str) or not request_key.strip():
            raise BudgetValidationError("request_key must be a non-empty string")
        if request_key != request_key.strip():
            raise BudgetValidationError("request_key cannot have surrounding whitespace")
        if access not in ACCESSES:
            raise BudgetValidationError(f"access must be one of: {', '.join(ACCESSES)}")
        validated_cost = _amounts(cost, "cost", allow_zero=False)
        if self.mode != "update" and access in ("network", "paid"):
            raise BudgetValidationError(f"{self.mode} mode disallows {access} reservations")
        fingerprint = _fingerprint(validated_cost, access)

        with _ExclusiveFileLock(self.lock_path):
            state = self._load()
            existing = state["reservations"].get(request_key)
            if existing is not None:
                if existing["cost_fingerprint"] != fingerprint:
                    raise BudgetConflict("request_key was already reserved with different cost or access")
                return self._result(state, existing, True)

            proposed = {
                name: state["spent"][name] + validated_cost[name] for name in DIMENSIONS
            }
            exceeded = [
                name for name in DIMENSIONS if proposed[name] > state["limits"][name]
            ]
            if exceeded:
                raise BudgetExceeded("budget exceeded for: " + ", ".join(exceeded))

            reservation = {
                "request_key": request_key,
                "cost": validated_cost,
                "access": access,
                "cost_fingerprint": fingerprint,
                "reserved_at": utc_now(),
            }
            state["reservations"][request_key] = reservation
            state["spent"] = proposed
            state["updated_at"] = utc_now()
            state["checkpoint_sha256"] = _state_checksum(state)
            atomic_json(self.path, state)
            return self._result(state, reservation, False)

    def snapshot(self):
        with _ExclusiveFileLock(self.lock_path):
            return deepcopy(self._load())
