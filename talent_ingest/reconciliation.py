"""Evidence-bound reconciliation checkpoints; canonical entities are never merged."""
from copy import deepcopy

from .entity_resolution import name_key
from .source_registry import fingerprint

VERSION = "reconciliation:v1"
ITEM_KEYS = {"id", "version", "status", "reason", "entity_type", "raw_name", "alias_key",
             "context_company", "selected_id", "occurrences", "evidence", "decision", "checkpoint_sha256"}


class ReconciliationError(ValueError):
    """A reconciliation checkpoint is malformed, conflicted, or stale."""


def _checksum(item):
    return fingerprint({key: value for key, value in item.items() if key != "checkpoint_sha256"})


def _alias_key(resolver, decision):
    observation = decision["observation"]
    return fingerprint([decision["entity_type"], name_key(observation["name_raw"], resolver.policy),
                        observation["context_company"]])


def build_reconciliation_queue(resolver, observations, *, now):
    if not isinstance(observations, list) or not observations:
        raise ReconciliationError("non-empty observation list required")
    by_id = {}
    for observation in observations:
        decision = resolver.resolve(deepcopy(observation), now=now)
        checkpoint_id = fingerprint([VERSION, decision["input_fingerprint"]])[:15]
        if checkpoint_id in by_id:
            if fingerprint(by_id[checkpoint_id]["decision"]) != fingerprint(decision):
                raise ReconciliationError("checkpoint identifier collision")
            by_id[checkpoint_id]["occurrences"] += 1
            continue
        selected = decision.get("selected_id", "")
        if decision.get("outcome") == "matched" and selected and not decision.get("contradictions"):
            status, reason = "ready_alias", "validated_resolver_match"
        elif decision.get("contradictions") or decision.get("candidate_count", 0) > 1:
            status, reason = "conflict", "resolver_conflict_or_duplicate"
        else:
            status, reason = "unresolved", "no_validated_unique_identity"
        obs = decision["observation"]
        by_id[checkpoint_id] = {
            "id": checkpoint_id, "version": VERSION, "status": status, "reason": reason,
            "entity_type": decision["entity_type"], "raw_name": obs["name_raw"],
            "alias_key": _alias_key(resolver, decision), "context_company": obs["context_company"],
            "selected_id": selected, "occurrences": 1, "evidence": deepcopy(obs["evidence"]),
            "decision": deepcopy(decision),
        }
    groups = {}
    for item in by_id.values():
        if item["status"] == "ready_alias":
            groups.setdefault(item["alias_key"], {}).setdefault(item["selected_id"], []).append(item)
    for selected in groups.values():
        if len(selected) > 1:
            for items in selected.values():
                for item in items:
                    item["status"] = "conflict"
                    item["reason"] = "alias_resolves_to_multiple_canonical_ids"
    items = sorted(by_id.values(), key=lambda item: item["id"])
    for item in items:
        item["checkpoint_sha256"] = _checksum(item)
    return {"version": VERSION, "authority": "entity_resolver", "items": items,
            "queue_fingerprint": fingerprint(items)}


def _live_alias_conflict(resolver, item):
    kind = item["entity_type"]
    target_field = "person" if kind == "person" else "company"
    other_field = "company" if kind == "person" else "person"
    observation = item["decision"]["observation"]
    wanted = name_key(observation["name_raw"], resolver.policy)
    for alias in resolver.client.records("entity_aliases"):
        if (alias.get("status") != "accepted" or alias.get("alias_type") not in
                ("name", "former_name", "abbreviation") or alias.get(other_field)):
            continue
        if kind == "person" and alias.get("context_company", "") not in ("", observation["context_company"]):
            continue
        if name_key(alias.get("alias_raw", ""), resolver.policy) != wanted:
            continue
        target = alias.get(target_field, "")
        if target and target != item["selected_id"]:
            return True
    return False


def apply_reconciliation_item(resolver, item, *, now):
    item = deepcopy(item)
    if not isinstance(item, dict) or set(item) != ITEM_KEYS or item.get("version") != VERSION:
        raise ReconciliationError("invalid reconciliation checkpoint")
    if item.get("checkpoint_sha256") != _checksum(item):
        raise ReconciliationError("reconciliation checkpoint checksum mismatch")
    decision = item.get("decision")
    if item.get("status") != "ready_alias" or not isinstance(decision, dict) or decision.get("outcome") != "matched":
        raise ReconciliationError("checkpoint is not an applicable validated alias")
    observation = decision.get("observation", {})
    expected_id = fingerprint([VERSION, decision.get("input_fingerprint")])[:15]
    if (item.get("id") != expected_id or item.get("reason") != "validated_resolver_match"
            or type(item.get("occurrences")) is not int or item["occurrences"] < 1
            or decision.get("selected_id") != item.get("selected_id")
            or decision.get("entity_type") != item.get("entity_type")
            or observation.get("name_raw") != item.get("raw_name")
            or observation.get("context_company") != item.get("context_company")
            or observation.get("evidence") != item.get("evidence")
            or _alias_key(resolver, decision) != item.get("alias_key")):
        raise ReconciliationError("checkpoint decision bindings mismatch")
    if _live_alias_conflict(resolver, item):
        raise ReconciliationError("live alias conflict")
    return resolver.persist(decision, now=now)
