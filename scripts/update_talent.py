"""Run a checkpointed update cycle from PocketBase population records.

Modes are offline-audit, verify and update. Update mode requires an explicit
stage module and configured budgets. Provider and database operations belong
to the supplied stage functions; this command coordinates their execution."""
import argparse
import importlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from talent_ingest import update_run
from talent_ingest.monthly_run import RunLockedError
from talent_ingest.update_plan import plan_update

STAGE_CALLABLE = "stage_functions"


def _client(url, token):
    from talent_ingest.relational_schema import SandboxClient
    return SandboxClient(url, token)


def _load_stage_functions(name):
    """Import operator-supplied stage callables. Absence is fatal, never defaulted."""
    module = importlib.import_module(name)
    factory = getattr(module, STAGE_CALLABLE, None)
    if not callable(factory):
        raise ValueError(
            f"--stage-module {name!r} must expose a callable {STAGE_CALLABLE}() returning "
            "a mapping of stage name to stage callable"
        )
    functions = factory()
    if not isinstance(functions, dict) or not functions:
        raise ValueError(f"{name}.{STAGE_CALLABLE}() must return a non-empty mapping")
    unknown = sorted(set(functions) - set(update_run.STAGES))
    if unknown:
        raise ValueError("unknown stage(s): " + ", ".join(unknown))
    if any(not callable(value) for value in functions.values()):
        raise ValueError(f"{name}.{STAGE_CALLABLE}() values must all be callable")
    return functions


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", required=True, choices=list(update_run.MODES))
    parser.add_argument("--cycle", required=True, help="Monthly cycle, YYYY-MM")
    parser.add_argument("--jobs-root", default=str(ROOT / "var" / "jobs"),
                        help="Local run-checkpoint root (ETL bookkeeping, not canonical)")
    parser.add_argument("--pb-url", help="Loopback PocketBase origin; required outside offline-audit")
    parser.add_argument("--config-sha256", help="Lowercase SHA-256 of the frozen run config")
    parser.add_argument("--batch", action="append", default=[],
                        help="Organisation record ID; may repeat. Only narrows PocketBase's population")
    parser.add_argument("--stage-module",
                        help="Importable module exposing stage_functions(); required by --mode update")
    parser.add_argument("--max-attempts", type=int, default=update_run.DEFAULT_MAX_ATTEMPTS)
    args = parser.parse_args(argv)

    jobs_root = Path(args.jobs_root)

    if args.mode == "offline-audit":
        if args.pb_url or args.stage_module:
            print("ERROR: offline-audit opens no connection and dispatches nothing; "
                  "--pb-url/--stage-module are not accepted", file=sys.stderr)
            return 1
        report = update_run.audit_report(jobs_root, args.cycle)
        if report is None:
            print(json.dumps({"mode": args.mode, "cycle": args.cycle, "run": None,
                              "detail": "no local run checkpoint exists for this cycle"}, indent=2))
            return 0
        print(json.dumps({"mode": args.mode, **report}, indent=2))
        return 4 if report["pending"] or report["needs_reconciliation"] else 0

    if not args.pb_url or not args.config_sha256:
        print("ERROR: --pb-url and --config-sha256 are required outside offline-audit", file=sys.stderr)
        return 1
    token = os.getenv("TALENT_PB_TOKEN", "")
    if not token:
        print("ERROR: set TALENT_PB_TOKEN (never pass a token as a command-line argument)", file=sys.stderr)
        return 1

    stage_functions = {}
    if args.mode == "update":
        if not args.stage_module:
            print("ERROR: --mode update requires --stage-module; this CLI has no built-in "
                  "fetch/extract implementation and will not dispatch without operator-supplied, "
                  "deployment-reviewed stage callables", file=sys.stderr)
            return 1
        try:
            stage_functions = _load_stage_functions(args.stage_module)
        except (ImportError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    elif args.stage_module:
        print("ERROR: --stage-module implies dispatch, which --mode verify forbids", file=sys.stderr)
        return 1

    try:
        from talent_ingest.read_model import acquire_population
        client = _client(args.pb_url, token)
        population = acquire_population(client)
        plan = plan_update(
            population["collections"]["organisations"],
            population["collections"]["coverage_memberships"],
            population["collections"]["coverage_groups"],
            population["collections"]["source_registry"],
            cycle=args.cycle,
            as_of=datetime.now(timezone.utc),
            config_sha256=args.config_sha256,
            batch_ids=args.batch or None,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        with update_run.run_lock(jobs_root, args.cycle):
            run = update_run.get_or_create_run(jobs_root, plan, mode=args.mode)
            if args.mode == "update":
                for company in list(update_run.pending_companies(run)):
                    job = run["jobs"][company]
                    for stage in update_run.STAGES[len(job["checkpoint"]):]:
                        stage_fn = stage_functions.get(stage)
                        if stage_fn is None:
                            break
                        update_run.run_stage(
                            jobs_root, run, company, stage, stage_fn,
                            mode=args.mode, max_attempts=args.max_attempts)
                        if run["jobs"][company]["status"] != "pending":
                            break
    except RunLockedError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except update_run.ReconciliationRequiredError as exc:
        # A dispatched-but-unconfirmed spend needs an explicit operator decision; never
        # re-dispatch and never report the run as clean.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4

    report = update_run.run_report(run)
    print(json.dumps({
        "mode": args.mode,
        "plan_id": plan["plan_id"],
        "baseline_sha256": plan["baseline_sha256"],
        "population_acquisition_version": population["population_acquisition_version"],
        "planned_jobs": len(plan["jobs"]),
        "planned_fetches": len(plan["fetches"]),
        "plan_holds": len(plan["holds"]),
        **report,
    }, indent=2))
    if report["failed_terminal"]:
        return 3
    if report["pending"] or report["needs_reconciliation"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
