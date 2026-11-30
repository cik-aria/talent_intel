"""Parse content and send only uncached snippets to the supplied model callable.

Cache keys include content, parser, policy and candidate revisions. Dispatch
requires a new budget reservation. Completed matching results can be reused;
failed results cannot. Atomic immutable cache files avoid partial writes."""
import json
from pathlib import Path

from .artifacts import atomic_json, utc_now
from .run_budget import BudgetExceeded
from .source_registry import fingerprint
from .update_run import preflight

ROUTING_VERSION = "snippet-routing:v1"


class SnippetRoutingError(ValueError):
    """Parser output, plan or cache entry is malformed."""


def _validate_snippets(snippets):
    if not isinstance(snippets, list):
        raise SnippetRoutingError("parser must return a list of snippets")
    keys = set()
    for snippet in snippets:
        if not isinstance(snippet, dict) or set(snippet) != {"key", "content"}:
            raise SnippetRoutingError("each snippet must be {'key', 'content'}")
        if not isinstance(snippet["key"], str) or not snippet["key"]:
            raise SnippetRoutingError("snippet key must be a non-empty string")
        if snippet["key"] in keys:
            raise SnippetRoutingError("duplicate snippet key: " + snippet["key"])
        keys.add(snippet["key"])
        try:
            fingerprint(snippet["content"])
        except ValueError as exc:
            raise SnippetRoutingError(
                "snippet content must be canonical JSON: " + snippet["key"]) from exc
    return snippets


def parse_snippets(parser, content):
    """Run the deterministic parser first; its output is the only thing a model ever sees."""
    if not callable(parser):
        raise SnippetRoutingError("parser must be callable")
    return _validate_snippets(parser(content))


def cache_scope(*, parser_version, policy_version, candidate_revisions):
    for label, value in (("parser_version", parser_version), ("policy_version", policy_version)):
        if not isinstance(value, str) or not value:
            raise SnippetRoutingError(label + " must be a non-empty string")
    if not isinstance(candidate_revisions, dict):
        raise SnippetRoutingError("candidate_revisions must be the resolver's baseline dict")
    return fingerprint([ROUTING_VERSION, parser_version, policy_version, candidate_revisions])


def _entry_path(cache_root, scope, sha):
    return Path(cache_root).resolve() / "snippet_cache" / scope / (sha + ".json")


def _read_completed(path):
    if not path.exists():
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(entry, dict) or entry.get("status") != "completed":
        return None
    return entry


def route_snippets(cache_root, snippets, *, parser_version, policy_version, candidate_revisions):
    """Pure routing decision: which snippets reuse a cached model result and which changed.

    Performs no dispatch and no reservation; the returned plan carries every cache hit's
    result so a caller with zero changed snippets never needs a budget at all.
    """
    snippets = _validate_snippets(snippets)
    scope = cache_scope(parser_version=parser_version, policy_version=policy_version,
                        candidate_revisions=candidate_revisions)
    reused, changed = [], []
    for snippet in snippets:
        sha = fingerprint(snippet["content"])
        entry = _read_completed(_entry_path(cache_root, scope, sha))
        item = {"key": snippet["key"], "sha256": sha, "content": snippet["content"]}
        if entry is not None:
            reused.append({**item, "result": entry["result"]})
        else:
            changed.append(item)
    return {
        "version": ROUTING_VERSION,
        "scope": scope,
        "parser_version": parser_version,
        "policy_version": policy_version,
        "reused": reused,
        "changed": changed,
        "network_performed": False,
    }


def execute_routing(cache_root, plan, *, mode, budget=None, model=None, cost=None, attempt=1):
    """Dispatch only the plan's changed snippets, each behind its own budget reservation.

    Reservation happens before the model is called; the model runs only when the reservation
    is freshly authorized. A reused reservation (a replay after a crash between reserve and
    cache write) is a receipt, not permission: it is resolved from the cache if a completed
    entry now exists, otherwise reported as uncertain with its spend retained. A genuinely
    new attempt at an uncertain snippet needs a distinct `attempt` number, which yields a new
    request key and therefore a new reservation - never a silent re-dispatch under the old
    key. BudgetExceeded stops further dispatch and reports the remaining snippets as
    budget_exhausted; results already dispatched stay cached.
    """
    if not isinstance(plan, dict) or plan.get("version") != ROUTING_VERSION:
        raise SnippetRoutingError("a route_snippets plan is required")
    if type(attempt) is not int or attempt < 1:
        raise SnippetRoutingError("attempt must be a positive integer")
    results = {item["key"]: item["result"] for item in plan["reused"]}
    report = {"reused": len(plan["reused"]), "dispatched": 0, "cached_after_dispatch": 0,
              "uncertain": [], "failed": [], "budget_exhausted": []}
    if not plan["changed"]:
        return {"results": results, **report}

    preflight(mode, dispatch=True)
    if budget is None or not callable(model) or cost is None:
        raise SnippetRoutingError("changed snippets require budget, model and cost")

    exhausted = False
    for item in plan["changed"]:
        key = item["key"]
        if exhausted:
            report["budget_exhausted"].append(key)
            continue
        request_key = fingerprint([ROUTING_VERSION, plan["scope"], item["sha256"], attempt])
        try:
            reservation = budget.reserve(request_key, cost, access="paid")
        except BudgetExceeded:
            exhausted = True
            report["budget_exhausted"].append(key)
            continue
        path = _entry_path(cache_root, plan["scope"], item["sha256"])
        if not reservation["dispatch_authorized"]:
            entry = _read_completed(path)
            if entry is None:
                report["uncertain"].append(key)
            else:
                results[key] = entry["result"]
                report["reused"] += 1
            continue
        report["dispatched"] += 1
        try:
            result = model(item["content"])
        except Exception as exc:  # noqa: BLE001 - recorded per snippet, spend retained
            report["failed"].append({"key": key, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not isinstance(result, dict):
            report["failed"].append({"key": key, "error": "model returned a non-object result"})
            continue
        try:
            fingerprint(result)
        except ValueError:
            report["failed"].append({"key": key, "error": "model result is not canonical JSON"})
            continue
        if not path.exists():
            atomic_json(path, {"status": "completed", "sha256": item["sha256"], "scope": plan["scope"],
                               "request_key": request_key, "result": result, "recorded_at": utc_now()})
        results[key] = result
        report["cached_after_dispatch"] += 1
    return {"results": results, **report}
