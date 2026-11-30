"""Run company update stages with checkpoints and bounded provider spending.

Stages run in discovery, capture, extract, resolve, verify, apply and publish
order. The runner records each transition under var/jobs/update/<cycle>/.
Stage callbacks perform the actual work.

Offline-audit reads existing state only. Verify can check freshness and write
local checkpoints, but cannot dispatch paid calls or canonical writes. Update
permits configured provider calls and database operations.

Request keys deduplicate dispatches across companies. A spent reservation
without a recorded result requires reconciliation; it never authorises an
automatic repeat. Cached capture and extraction reuse require matching
content, policy and a bounded freshness interval."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from .artifacts import (
    atomic_json,
    find_prior_manifest,
    find_reusable_extraction,
    record_extraction_attempt,
    unchanged_since_last_fetch,
    utc_now,
)
from .monthly_run import RunLock
from .run_budget import BudgetConflict, BudgetExceeded, BudgetValidationError

SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 3

MODES = ("offline-audit", "verify", "update")

# Stage and execution mode both use the name verify, but are separate values.
STAGES = ("discovery", "capture", "extract", "resolve", "verify", "apply", "publish")

TERMINAL_JOB_STATUSES = ("succeeded", "failed_terminal", "needs_reconciliation")


class UpdateRunValidationError(ValueError):
    """Caller input or persisted run state is invalid."""


class ModeError(RuntimeError):
    """The requested execution mode forbids the attempted action."""


class StageOrderError(RuntimeError):
    """A stage was attempted out of its required discovery..publish order."""


class ReconciliationRequiredError(RuntimeError):
    """A durable budget reservation exists with no recorded stage outcome.

    Raised instead of either re-dispatching (possible double spend/double write) or
    silently marking the stage succeeded (overstating progress without proof). The job is
    left in status 'needs_reconciliation'; only an explicit reconcile_stage() call may move
    it forward.
    """


def preflight(mode, *, dispatch=None, canonical_write=False, local_write=False):
    """Validate an intended action against an execution mode; raise ModeError if disallowed.

    dispatch: truthy when the caller is about to reserve/consume provider budget (anything
    requiring run_budget's dispatch_authorized=True).
    canonical_write: truthy when the caller is about to perform (or record as performed) a
    canonical-shaped write, e.g. an apply/publish stage outcome.
    local_write: truthy when the caller is about to persist any local checkpoint state at
    all, even non-canonical bookkeeping.
    """
    if mode not in MODES:
        raise UpdateRunValidationError(f"mode must be one of: {', '.join(MODES)}")
    if mode == "offline-audit" and (dispatch is not None or canonical_write or local_write):
        raise ModeError("offline-audit mode permits no network access and no writes of any kind")
    if mode == "verify" and dispatch is not None:
        raise ModeError("verify mode forbids provider dispatch")
    if mode == "verify" and canonical_write:
        raise ModeError("verify mode forbids canonical writes")
    return True


def _run_dir(jobs_root, cycle):
    return Path(jobs_root).resolve() / "update" / cycle


def _run_path(jobs_root, cycle):
    return _run_dir(jobs_root, cycle) / "run.json"


def _save_run(jobs_root, run):
    atomic_json(_run_path(jobs_root, run["cycle"]), run)


def _load_run(jobs_root, cycle):
    return json.loads(_run_path(jobs_root, cycle).read_text(encoding="utf-8"))


def run_lock(jobs_root, cycle):
    """One exclusive lock per cycle, reusing monthly_run's exact-create lock primitive.

    Namespaced "update-<cycle>" (monthly_run's own month keys are always exactly YYYY-MM)
    so a shared jobs_root never collides an update run's lock with a real monthly_run.py
    source-fetch run for the same calendar month.
    """
    return RunLock(jobs_root, "update-" + cycle)


def get_or_create_run(jobs_root, plan, *, mode):
    """Idempotent per plan['cycle']: the first call creates one job per plan job, fixed at
    creation exactly like monthly_run.get_or_create_run - a later call with a different plan
    for the same cycle does not retroactively change the run's company set. Every subsequent
    call for the same cycle returns the persisted run, requeuing any job left mid-flight
    ('running') by a crashed process back to 'pending' - the same reload discipline
    monthly_run.get_or_create_run already uses, extended with the reservation-vs-checkpoint
    check that happens lazily inside run_stage rather than eagerly here.
    """
    if mode not in MODES:
        raise UpdateRunValidationError(f"mode must be one of: {', '.join(MODES)}")
    cycle = plan.get("cycle")
    if not isinstance(cycle, str) or not cycle:
        raise UpdateRunValidationError("plan.cycle must be a non-empty string")
    path = _run_path(jobs_root, cycle)
    if path.exists():
        run = _load_run(jobs_root, cycle)
        if run.get("mode") != mode:
            raise UpdateRunValidationError(
                f"run for cycle {cycle!r} was created in mode {run.get('mode')!r}, "
                f"cannot resume it as {mode!r}"
            )
        stale = [job for job in run["jobs"].values() if job["status"] == "running"]
        if stale:
            for job in stale:
                job["status"] = "pending"
                job["updated_at"] = utc_now()
            _save_run(jobs_root, run)
        return run

    jobs = {}
    for job_plan in plan.get("jobs", []):
        company = job_plan["company"]
        jobs[company] = {
            "company": company,
            "org_id": job_plan.get("org_id", ""),
            "groups": list(job_plan.get("groups", [])),
            "endpoints": job_plan.get("endpoints", []),
            "status": "pending",
            "checkpoint": [],
            "attempts": {},
            "results": {},
            "last_error": None,
            "reconciliation": None,
            "updated_at": utc_now(),
        }
    run = {
        "schema_version": SCHEMA_VERSION,
        "kind": "local_update_run_checkpoint",
        "canonical": False,
        "cycle": cycle,
        "run_id": uuid4().hex,
        "mode": mode,
        "plan_id": plan.get("plan_id"),
        "dispatch_outcomes": {},
        "created_at": utc_now(),
        "jobs": jobs,
    }
    _save_run(jobs_root, run)
    return run


def _complete_stage(job, stage, result):
    job["checkpoint"].append(stage)
    job["results"][stage] = result
    job["status"] = "succeeded" if stage == STAGES[-1] else "pending"
    job["last_error"] = None
    job["updated_at"] = utc_now()


def _record_job_failure(job, stage, exc, max_attempts):
    attempts = job["attempts"].get(stage, 0) + 1
    job["attempts"][stage] = attempts
    job["last_error"] = f"{type(exc).__name__}: {exc}"
    job["status"] = "failed_retryable" if attempts < max_attempts else "failed_terminal"
    job["updated_at"] = utc_now()


def _validate_dispatch(dispatch):
    if not isinstance(dispatch, dict) or not {"request_key", "cost", "access"} <= set(dispatch):
        raise UpdateRunValidationError(
            "dispatch must be an object with request_key, cost and access"
        )
    request_key = dispatch["request_key"]
    if not isinstance(request_key, str) or not request_key:
        raise UpdateRunValidationError("dispatch.request_key must be a non-empty string")
    return request_key


def capture_reuse_outcome(root, *, org_id, before_run_id, max_age_hours, now=None):
    """Return an existing capture only when it meets the supplied freshness limit.
    
    max_age_hours is required to prevent unbounded reuse. Return None when a new
    capture is needed, otherwise return a result for run_stage(reuse=...)."""
    if not isinstance(max_age_hours, (int, float)) or max_age_hours <= 0:
        raise UpdateRunValidationError("max_age_hours must be a positive number")
    prior = find_prior_manifest(
        root, org_id, before_run_id=before_run_id, max_age_hours=max_age_hours, now=now
    )
    if prior is None:
        return None
    return {
        "reused": True,
        "reason": "fresh_prior_capture",
        "manifest": prior,
    }


def extract_reuse_outcome(root, manifest_path, *, org_id, max_age_hours, method="reused-extract",
                           now=None):
    """Content-hash reuse check for an extract stage.

    Requires the caller to have already captured today's content for real (a capture stage
    must actually run before this can apply - there is nothing to compare otherwise) and
    saved it via artifacts.save_snapshot(), producing `manifest_path`. Only reuses a prior
    extraction when: (1) a matching prior manifest for the same org exists, byte-identical to
    today's content, no older than max_age_hours (artifacts.unchanged_since_last_fetch(), same
    mandatory bound as capture_reuse_outcome - see its docstring); and (2) that prior manifest
    has a 'completed' extraction attempt recorded against it
    (artifacts.find_reusable_extraction(), which never returns a 'failed' attempt - a prior
    extraction that produced nothing usable is always retried for real, never silently
    propagated forever).

    On a hit, also records a new 'reused' attempt against today's manifest via
    artifacts.record_extraction_attempt() - mirrors scripts/engine_prototype.py's own reuse
    path exactly, so "when was this last checked" stays honest even though nothing was
    re-extracted, without this module having to invent its own extraction-attempt ledger.

    Returns a reuse result dict for run_stage's reuse= parameter, or None when no reusable
    extraction exists and a real (paid) extraction dispatch is required.
    """
    if not isinstance(max_age_hours, (int, float)) or max_age_hours <= 0:
        raise UpdateRunValidationError("max_age_hours must be a positive number")
    prior = unchanged_since_last_fetch(root, manifest_path, max_age_hours=max_age_hours, now=now)
    if prior is None:
        return None
    attempt = find_reusable_extraction(root, prior)
    if attempt is None:
        return None
    record_extraction_attempt(
        root, source_manifest=manifest_path, org_id=org_id,
        method=method, status="reused", result=attempt.get("result"),
    )
    return {
        "reused": True,
        "reason": "unchanged_content",
        "manifest": prior,
        "attempt": attempt,
    }


def run_stage(
    jobs_root,
    run,
    company,
    stage,
    stage_fn,
    *,
    mode,
    budget=None,
    dispatch=None,
    reuse=None,
    canonical_write=False,
    max_attempts=DEFAULT_MAX_ATTEMPTS,
):
    """Advance one company's job by exactly one stage, persisting a checkpoint after every
    state transition (same atomic-write-after-every-step discipline as monthly_run.run_job).

    stage_fn(job) is invoked at most once per successful dispatch; on failure it may raise.
    dispatch, when given, is {"request_key": str, "cost": {...}, "access": "network"|"paid"}
    describing the provider spend the stage is about to consume; `budget` must then be a
    run_budget.BudgetLedger. Reservation happens before stage_fn is ever called; stage_fn only
    runs when the reservation is freshly authorized (reservation["dispatch_authorized"] is
    True). A reused reservation never re-invokes stage_fn - it is a receipt, not permission -
    and is instead resolved by looking up this run's own durable dispatch_outcomes record for
    the same request_key: if that record shows the dispatch already completed, its result is
    reused for this job's checkpoint without touching the network/provider again (this is how
    several companies sharing one update_plan fetch_id are served by a single dispatch); if no
    such record exists, budget disagrees with this run's own checkpoint about what happened
    and the job is parked in needs_reconciliation rather than guessed at either way.

    reuse, when given, is a zero-argument callable (typically capture_reuse_outcome() or
    extract_reuse_outcome() above, partially applied by the caller) consulted before any
    reservation or dispatch is attempted. If it returns a non-None result, stage_fn is never
    called and no budget is reserved - the stage completes immediately from that result,
    recorded into this run's own dispatch_outcomes under `dispatch`'s request_key (when a
    dispatch was also given) via the exact same outcome-record-then-checkpoint path a
    shared-fetch dedup reuse already takes, so later inspection cannot tell "reused because
    another company's dispatch already covered this exact URL" apart from "reused because
    this company's own recent content was unchanged" except by each outcome's `source` tag.
    A local reuse check is not a provider dispatch, so it is attempted under verify mode too
    (which may check freshness but must never actually dispatch) - only once reuse comes back
    None does this function fall through to preflight's dispatch check and, in verify mode,
    fail closed exactly as it always has.
    """
    if run.get("mode") != mode:
        raise UpdateRunValidationError(
            f"run was created in mode {run.get('mode')!r}, cannot operate on it as {mode!r}"
        )
    if stage not in STAGES:
        raise UpdateRunValidationError(f"stage must be one of: {', '.join(STAGES)}")
    if company not in run["jobs"]:
        raise UpdateRunValidationError(f"unknown company job: {company}")

    job = run["jobs"][company]

    if stage in job["checkpoint"]:
        return job  # already durably completed; resuming must not redo finished work

    if job["status"] == "needs_reconciliation":
        raise ReconciliationRequiredError(
            f"{company}:{job['reconciliation']['stage']} is awaiting reconciliation; "
            "call reconcile_stage() before retrying any further stage"
        )
    if job["status"] == "failed_terminal":
        raise UpdateRunValidationError(
            f"{company} exhausted its retry budget; no further stage attempts are permitted"
        )

    expected_index = len(job["checkpoint"])
    if STAGES.index(stage) != expected_index:
        raise StageOrderError(
            f"{company}: stage {stage!r} cannot run before completing "
            f"{STAGES[expected_index]!r} (next required stage)"
        )

    preflight(mode, canonical_write=canonical_write, local_write=True)

    if reuse is not None:
        reused_result = reuse()
        if reused_result is not None:
            if dispatch is not None:
                request_key = _validate_dispatch(dispatch)
                run.setdefault("dispatch_outcomes", {})[request_key] = {
                    "status": "completed",
                    "result": reused_result,
                    "updated_at": utc_now(),
                    "source": "content_reuse",
                }
            _complete_stage(job, stage, reused_result)
            _save_run(jobs_root, run)
            return job

    if dispatch is not None:
        preflight(mode, dispatch=dispatch)

    if dispatch is None:
        job["status"] = "running"
        job["updated_at"] = utc_now()
        _save_run(jobs_root, run)
        try:
            result = stage_fn(job)
        except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
            _record_job_failure(job, stage, exc, max_attempts)
            _save_run(jobs_root, run)
            return job
        _complete_stage(job, stage, result)
        _save_run(jobs_root, run)
        return job

    request_key = _validate_dispatch(dispatch)
    if budget is None:
        raise UpdateRunValidationError("dispatch requires a run_budget.BudgetLedger as budget=")

    try:
        reservation = budget.reserve(
            request_key, dispatch["cost"], access=dispatch["access"]
        )
    except BudgetExceeded as exc:
        _record_job_failure(job, stage, exc, max_attempts)
        _save_run(jobs_root, run)
        return job
    # BudgetValidationError / BudgetConflict indicate a caller bug (malformed cost, or the
    # same request_key reused for a different cost/access) - those propagate rather than
    # being recorded as an ordinary job failure.

    outcomes = run.setdefault("dispatch_outcomes", {})

    if reservation["dispatch_authorized"]:
        job["status"] = "running"
        job["updated_at"] = utc_now()
        _save_run(jobs_root, run)
        try:
            result = stage_fn(job)
        except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
            _record_job_failure(job, stage, exc, max_attempts)
            _save_run(jobs_root, run)
            return job
        outcomes[request_key] = {
            "status": "completed",
            "result": result,
            "updated_at": utc_now(),
        }
        _complete_stage(job, stage, result)
        _save_run(jobs_root, run)
        return job

    # Reused reservation: a receipt, never fresh permission. Look for this run's own durable
    # record of what actually happened for this request_key.
    outcome = outcomes.get(request_key)
    if outcome is not None and outcome.get("status") == "completed":
        _complete_stage(job, stage, outcome["result"])
        _save_run(jobs_root, run)
        return job

    job["status"] = "needs_reconciliation"
    job["reconciliation"] = {
        "stage": stage,
        "request_key": request_key,
        "reason": "budget_reservation_exists_without_recorded_outcome",
        "detected_at": utc_now(),
    }
    job["updated_at"] = utc_now()
    _save_run(jobs_root, run)
    raise ReconciliationRequiredError(
        f"{company}:{stage} needs reconciliation: budget already shows request_key "
        f"{request_key!r} reserved, but this run has no recorded outcome for it"
    )


def reconcile_stage(jobs_root, run, company, *, mode, resolution, result=None, note="",
                     max_attempts=DEFAULT_MAX_ATTEMPTS):
    """Explicitly resolve a needs_reconciliation job after out-of-band audit evidence.

    resolution="confirmed_completed": the stage's dispatched work is now known (from provider
    or audit evidence, never guessed) to have actually finished; `result` is required and is
    recorded as this run's durable outcome for the ambiguous request_key, then the stage's
    checkpoint completes exactly as a fresh dispatch would have.
    resolution="confirmed_failed": the dispatched work is now known to have not completed;
    the job returns to failed_retryable/failed_terminal per its attempt budget. The spent
    reservation is never refunded (matching run_budget's own no-refund contract) and this
    function does not create a new request_key - a deliberate retry attempt must use a new,
    distinct request_key, exactly as run_budget.py's own contract requires.

    Only permitted in mode="update": reconciling an ambiguous dispatch is itself a decision
    about live provider/budget state, never something offline-audit or verify may do.
    """
    if mode != "update":
        raise ModeError("reconciliation is only permitted in update mode")
    if run.get("mode") != mode:
        raise UpdateRunValidationError(
            f"run was created in mode {run.get('mode')!r}, cannot operate on it as {mode!r}"
        )
    if resolution not in ("confirmed_completed", "confirmed_failed"):
        raise UpdateRunValidationError(
            "resolution must be 'confirmed_completed' or 'confirmed_failed'"
        )
    if company not in run["jobs"]:
        raise UpdateRunValidationError(f"unknown company job: {company}")
    job = run["jobs"][company]
    if job["status"] != "needs_reconciliation" or not job.get("reconciliation"):
        raise UpdateRunValidationError(f"{company} is not awaiting reconciliation")

    info = job["reconciliation"]
    stage = info["stage"]

    if resolution == "confirmed_completed":
        if result is None:
            raise UpdateRunValidationError("confirmed_completed requires a result")
        run.setdefault("dispatch_outcomes", {})[info["request_key"]] = {
            "status": "completed",
            "result": result,
            "updated_at": utc_now(),
            "reconciled": True,
        }
        _complete_stage(job, stage, result)
    else:
        attempts = job["attempts"].get(stage, 0) + 1
        job["attempts"][stage] = attempts
        job["status"] = "failed_retryable" if attempts < max_attempts else "failed_terminal"
        job["last_error"] = "reconciled: dispatched work confirmed not completed"
        job["updated_at"] = utc_now()

    job["reconciliation"] = {
        **info,
        "resolution": resolution,
        "note": note,
        "resolved_at": utc_now(),
    }
    _save_run(jobs_root, run)
    return job


def pending_companies(run):
    """Companies with unfinished, unblocked work - excludes succeeded, failed_terminal and
    needs_reconciliation (which require an explicit reconcile_stage() call, never an
    automatic retry)."""
    return [
        company for company, job in run["jobs"].items()
        if job["status"] in ("pending", "running", "failed_retryable")
    ]


def blocked_companies(run):
    """Companies parked in needs_reconciliation, awaiting an explicit decision."""
    return [
        company for company, job in run["jobs"].items()
        if job["status"] == "needs_reconciliation"
    ]


def run_freshness_repair(jobs_root, run, endpoint_ids, repair, *, mode):
    """Repair source endpoints after all company work has completed.
    
    Only update mode permits repair. The caller supplies a trusted repair
    callback returning recovered, replaced or exhausted. Each outcome is
    checkpointed before continuing; completed endpoints are not repeated.
    Callback failures are recorded per endpoint without aborting the rest."""
    preflight(mode, dispatch={"repair": True}, canonical_write=True, local_write=True)
    if run.get("mode") != mode:
        raise UpdateRunValidationError(
            f"run was created in mode {run.get('mode')!r}, cannot operate on it as {mode!r}")
    if not callable(repair):
        raise UpdateRunValidationError("repair must be a callable supplied by trusted orchestration")
    if not isinstance(endpoint_ids, list) or any(
            not isinstance(value, str) or not value for value in endpoint_ids):
        raise UpdateRunValidationError("endpoint_ids must be a list of non-empty endpoint IDs")
    if len(set(endpoint_ids)) != len(endpoint_ids):
        raise UpdateRunValidationError("endpoint_ids must not contain duplicates")
    unfinished = pending_companies(run) + blocked_companies(run)
    if unfinished:
        raise UpdateRunValidationError(
            "freshness repair runs only after the cycle's company work is finished; still "
            "unfinished: " + ", ".join(sorted(unfinished)))
    repairs = run.setdefault("repairs", {})
    for endpoint_id in endpoint_ids:
        if endpoint_id in repairs:
            continue  # already terminal in this run; never repair the same endpoint twice
        try:
            outcome = repair(endpoint_id)
        except Exception as exc:  # noqa: BLE001 - recorded per endpoint, never swallowed silently
            repairs[endpoint_id] = {"status": "repair_failed",
                                    "error": f"{type(exc).__name__}: {exc}",
                                    "updated_at": utc_now()}
            _save_run(jobs_root, run)
            continue
        status = outcome.get("status") if isinstance(outcome, dict) else None
        if status not in ("recovered", "replaced", "exhausted"):
            repairs[endpoint_id] = {"status": "repair_failed",
                                    "error": "repair callback returned an unsupported result",
                                    "updated_at": utc_now()}
        else:
            repairs[endpoint_id] = {**outcome, "updated_at": utc_now()}
        _save_run(jobs_root, run)
    return {endpoint_id: repairs[endpoint_id] for endpoint_id in endpoint_ids}


def repair_report(run):
    """Freshness-repair totals for this run. 'exhausted' and 'repair_failed' are reported
    separately from recovered/replaced so a failed repair can never read as a fresh source."""
    repairs = run.get("repairs", {})
    counts = {"recovered": 0, "replaced": 0, "exhausted": 0, "repair_failed": 0}
    for record in repairs.values():
        status = record.get("status")
        if status in counts:
            counts[status] += 1
    return {"endpoints_attempted": len(repairs), **counts}


def run_report(run):
    """Per-status company counts and per-stage completion totals for this run only. Mirrors
    monthly_run.monthly_report's scope discipline: this reports what THIS module tracked,
    nothing about what a stage_fn actually did beyond the result it returned."""
    jobs = list(run["jobs"].values())
    by_status = {}
    for job in jobs:
        by_status.setdefault(job["status"], []).append(job["company"])
    stage_completions = {stage: 0 for stage in STAGES}
    for job in jobs:
        for stage in job["checkpoint"]:
            stage_completions[stage] += 1
    return {
        "cycle": run["cycle"],
        "run_id": run["run_id"],
        "mode": run["mode"],
        "total_companies": len(jobs),
        "succeeded": len(by_status.get("succeeded", [])),
        "failed_terminal": len(by_status.get("failed_terminal", [])),
        "needs_reconciliation": len(by_status.get("needs_reconciliation", [])),
        "pending": (
            len(by_status.get("pending", []))
            + len(by_status.get("running", []))
            + len(by_status.get("failed_retryable", []))
        ),
        "by_status": {status: sorted(companies) for status, companies in by_status.items()},
        "stage_completions": stage_completions,
        "freshness_repair": repair_report(run),
    }


def audit_report(jobs_root, cycle):
    """Read-only status report over an existing run, safe under offline-audit mode: performs
    no network access and no writes of any kind. Returns None if no run exists yet for this
    cycle."""
    preflight("offline-audit")
    path = _run_path(jobs_root, cycle)
    if not path.exists():
        return None
    return run_report(_load_run(jobs_root, cycle))
