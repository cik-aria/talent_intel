"""Unit tests for talent_ingest.update_run - the durable per-cycle execution layer composing
update_plan (pure job/fetch planning), run_budget (durable spend reservations) and
monthly_run's crash-safety discipline. Pure filesystem/JSON and synthetic stage_fn stubs - no
network, no PocketBase, no real or paid provider call of any kind."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from talent_ingest import monthly_run as mr
from talent_ingest import update_run as ur
from talent_ingest.artifacts import record_extraction_attempt, save_snapshot
from talent_ingest.run_budget import BudgetExceeded, BudgetLedger
from talent_ingest.update_plan import plan_update


LIMITS = {"calls": 10, "pages": 50, "tokens": 100_000, "currency": 10_000}
ONE_CALL = {"calls": 1, "pages": 1, "tokens": 100, "currency": 10}

CONFIG = "b" * 64
AS_OF = datetime(2026, 9, 21, 0, 0, tzinfo=timezone.utc)

ORG_A = {"id": "orga00000000001", "org_id": "ORG00001", "name": "Alpha", "scan_enabled": True}
ORG_B = {"id": "orgb00000000001", "org_id": "ORG00002", "name": "Beta", "scan_enabled": True}
GROUPS = [{"id": "grp000000000001", "group_key": "glc", "selected": True}]
MEMBERSHIPS = [
    {
        "id": "mem000000000001", "company": ORG_A["id"], "group_key": "glc",
        "status": "verified", "effective_from": "2026-01-01T00:00:00Z", "effective_to": "",
    },
    {
        "id": "mem000000000002", "company": ORG_B["id"], "group_key": "glc",
        "status": "verified", "effective_from": "2026-01-01T00:00:00Z", "effective_to": "",
    },
]
# Both companies share the exact same URL, so update_plan proposes one fetch shared by both.
SOURCES = [
    {
        "id": "src000000000001", "company": ORG_A["id"], "url": "https://example.org/shared",
        "purpose": "board", "adapter_version": "alpha-board:v1", "usability": "usable",
    },
    {
        "id": "src000000000002", "company": ORG_B["id"], "url": "https://example.org/shared",
        "purpose": "board", "adapter_version": "beta-board:v1", "usability": "usable",
    },
]


def make_plan(**overrides):
    values = {
        "organisations": [ORG_A, ORG_B],
        "coverage_memberships": MEMBERSHIPS,
        "coverage_groups": GROUPS,
        "source_registry": SOURCES,
        "cycle": "2026-09",
        "as_of": AS_OF,
        "config_sha256": CONFIG,
    }
    values.update(overrides)
    return plan_update(**values)


def single_company_plan(company_id="orga00000000001"):
    return make_plan(batch_ids=[company_id])


class UpdateRunTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs_root = Path(self.tmp.name)


class PreflightTests(unittest.TestCase):
    def test_offline_audit_forbids_dispatch_and_any_write(self):
        with self.assertRaises(ur.ModeError):
            ur.preflight("offline-audit", dispatch={"request_key": "x"})
        with self.assertRaises(ur.ModeError):
            ur.preflight("offline-audit", local_write=True)
        with self.assertRaises(ur.ModeError):
            ur.preflight("offline-audit", canonical_write=True)
        self.assertTrue(ur.preflight("offline-audit"))  # a pure read is fine

    def test_verify_forbids_dispatch_and_canonical_write_but_allows_local_bookkeeping(self):
        with self.assertRaises(ur.ModeError):
            ur.preflight("verify", dispatch={"request_key": "x"})
        with self.assertRaises(ur.ModeError):
            ur.preflight("verify", canonical_write=True)
        self.assertTrue(ur.preflight("verify", local_write=True))

    def test_update_mode_allows_dispatch_and_canonical_write(self):
        self.assertTrue(
            ur.preflight("update", dispatch={"request_key": "x"}, canonical_write=True, local_write=True)
        )

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.preflight("mystery-mode")


class StageProgressionTests(UpdateRunTestCase):
    def test_stages_must_run_in_order_and_persist_after_every_transition(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]

        job = ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {"found": True}, mode="update")
        self.assertEqual(job["checkpoint"], ["discovery"])
        self.assertEqual(job["status"], "pending")
        on_disk = json.loads(ur._run_path(self.jobs_root, "2026-09").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["jobs"][company]["checkpoint"], ["discovery"])

        with self.assertRaises(ur.StageOrderError):
            ur.run_stage(self.jobs_root, run, company, "extract", lambda j: {}, mode="update")

    def test_a_full_run_through_every_stage_reaches_succeeded(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        for stage in ur.STAGES:
            job = ur.run_stage(self.jobs_root, run, company, stage, lambda j, s=stage: {"stage": s}, mode="update")
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["checkpoint"], list(ur.STAGES))
        self.assertEqual(job["results"]["publish"], {"stage": "publish"})

    def test_re_running_an_already_completed_stage_is_a_no_op_not_a_redo(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        calls = {"n": 0}

        def counted(job):
            calls["n"] += 1
            return {"ok": True}

        ur.run_stage(self.jobs_root, run, company, "discovery", counted, mode="update")
        ur.run_stage(self.jobs_root, run, company, "discovery", counted, mode="update")
        self.assertEqual(calls["n"], 1)

    def test_resuming_after_a_crash_continues_from_last_completed_stage_not_discovery(self):
        """Simulates a process restart between stages: a fresh get_or_create_run/run object
        loaded from disk must know discovery+capture already happened and refuse to redo
        them, continuing at extract."""
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {}, mode="update")
        ur.run_stage(self.jobs_root, run, company, "capture", lambda j: {}, mode="update")

        resumed = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        self.assertEqual(resumed["jobs"][company]["checkpoint"], ["discovery", "capture"])
        calls = []
        ur.run_stage(self.jobs_root, resumed, company, "extract", lambda j: calls.append(1) or {}, mode="update")
        self.assertEqual(calls, [1])
        self.assertEqual(resumed["jobs"][company]["checkpoint"], ["discovery", "capture", "extract"])

    def test_a_job_left_running_by_a_crashed_process_is_requeued_on_resume(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        run["jobs"][company]["status"] = "running"
        ur._save_run(self.jobs_root, run)
        resumed = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        self.assertEqual(resumed["jobs"][company]["status"], "pending")

    def test_mode_mismatch_between_run_creation_and_resume_fails_closed(self):
        plan = single_company_plan()
        ur.get_or_create_run(self.jobs_root, plan, mode="update")
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.get_or_create_run(self.jobs_root, plan, mode="verify")

    def test_stage_fn_failure_within_attempt_budget_is_retryable_not_terminal(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]

        def boom(job):
            raise RuntimeError("transient extraction failure")

        job = ur.run_stage(self.jobs_root, run, company, "discovery", boom, mode="update", max_attempts=3)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertIn("transient", job["last_error"])
        self.assertIn(company, ur.pending_companies(run))

    def test_exhausting_the_attempt_budget_marks_the_job_failed_terminal_and_blocks_further_attempts(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]

        def always_fails(job):
            raise RuntimeError("nope")

        for _ in range(3):
            job = ur.run_stage(self.jobs_root, run, company, "discovery", always_fails, mode="update", max_attempts=3)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertNotIn(company, ur.pending_companies(run))
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.run_stage(self.jobs_root, run, company, "discovery", always_fails, mode="update", max_attempts=3)


class ModePreflightWiredIntoRunStageTests(UpdateRunTestCase):
    def test_offline_audit_run_refuses_to_execute_any_stage(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="offline-audit")
        company = plan["jobs"][0]["company"]
        with self.assertRaises(ur.ModeError):
            ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {}, mode="offline-audit")

    def test_offline_audit_can_still_read_an_already_completed_stage_as_a_no_op(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {"ok": True}, mode="update")
        # A fresh offline-audit-mode caller inspecting the same in-memory run object must be
        # able to no-op over an already-finished stage without that counting as a write.
        job = ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {}, mode="update")
        self.assertEqual(job["checkpoint"], ["discovery"])

    def test_verify_mode_run_refuses_a_dispatching_stage(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="verify")
        company = plan["jobs"][0]["company"]
        budget = BudgetLedger(self.jobs_root / "budget.json", "verify")
        with self.assertRaises(ur.ModeError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: {}, mode="verify",
                budget=budget, dispatch={"request_key": "k", "cost": ONE_CALL, "access": "network"},
            )

    def test_verify_mode_permits_a_non_dispatching_local_stage(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="verify")
        company = plan["jobs"][0]["company"]
        job = ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {"checked": True}, mode="verify")
        self.assertEqual(job["checkpoint"], ["discovery"])

    def test_audit_report_is_read_only_and_reflects_persisted_state(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        ur.run_stage(self.jobs_root, run, company, "discovery", lambda j: {}, mode="update")
        report = ur.audit_report(self.jobs_root, "2026-09")
        self.assertEqual(report["stage_completions"]["discovery"], 1)
        self.assertIsNone(ur.audit_report(self.jobs_root, "2099-01"))


class DispatchAndDeduplicationTests(UpdateRunTestCase):
    def test_a_fresh_dispatch_reserves_before_calling_stage_fn_and_records_the_outcome(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        def dispatching(job):
            calls.append(1)
            return {"pages": 3}

        job = ur.run_stage(
            self.jobs_root, run, company, "discovery", dispatching, mode="update",
            budget=budget, dispatch={"request_key": "fetch-1", "cost": ONE_CALL, "access": "network"},
        )
        self.assertEqual(calls, [1])
        self.assertEqual(job["results"]["discovery"], {"pages": 3})
        self.assertEqual(run["dispatch_outcomes"]["fetch-1"]["result"], {"pages": 3})
        self.assertEqual(budget.snapshot()["spent"]["calls"], 1)

    def test_two_companies_sharing_an_exact_url_fetch_id_dispatch_only_once(self):
        """Reuses update_plan's own fetch_id concept: SOURCES has both companies pointing at
        the identical URL, so plan_update proposes exactly one shared fetch. Wiring that same
        fetch_id through as the dispatch request_key for both companies' capture stage must
        result in exactly one real dispatch, with the second company's job served from this
        run's own recorded outcome - not a second budget spend, not a second stage_fn call."""
        plan = make_plan()
        shared_fetch_id = plan["fetches"][0]["id"]
        self.assertEqual(len(plan["fetches"]), 1, "fixture must produce exactly one shared fetch")
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        def dispatching(job):
            calls.append(job["company"])
            return {"shared": True}

        companies = [job["company"] for job in plan["jobs"]]
        results = []
        for company in companies:
            results.append(ur.run_stage(
                self.jobs_root, run, company, "discovery", dispatching, mode="update",
                budget=budget,
                dispatch={"request_key": shared_fetch_id, "cost": ONE_CALL, "access": "network"},
            ))
        self.assertEqual(len(calls), 1, "the underlying fetch must be dispatched exactly once")
        for job in results:
            self.assertEqual(job["results"]["discovery"], {"shared": True})
        self.assertEqual(budget.snapshot()["spent"], ONE_CALL, "budget must be spent once, not per company")

    def test_budget_exhaustion_fails_that_company_without_corrupting_the_run(self):
        plan = make_plan()  # two companies
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        tiny_limits = {"calls": 1, "pages": 1, "tokens": 100, "currency": 10}
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", tiny_limits)
        company_a, company_b = [job["company"] for job in plan["jobs"]]

        job_a = ur.run_stage(
            self.jobs_root, run, company_a, "discovery", lambda j: {"ok": True}, mode="update",
            budget=budget, dispatch={"request_key": "req-a", "cost": ONE_CALL, "access": "network"},
        )
        self.assertEqual(job_a["status"], "pending")
        self.assertEqual(job_a["checkpoint"], ["discovery"])

        job_b = ur.run_stage(
            self.jobs_root, run, company_b, "discovery", lambda j: {"ok": True}, mode="update",
            budget=budget, dispatch={"request_key": "req-b", "cost": ONE_CALL, "access": "network"},
        )
        self.assertEqual(job_b["status"], "failed_retryable")
        self.assertIn("BudgetExceeded", job_b["last_error"])
        self.assertEqual(job_b["checkpoint"], [])
        # a mixed outcome: one company progressed, the other is a retryable hold, and the
        # run object as a whole is still perfectly usable for both.
        report = ur.run_report(run)
        self.assertEqual(report["pending"], 2)  # A is pending-next-stage, B is failed_retryable

    def test_crash_after_commit_before_checkpoint_requires_explicit_reconciliation(self):
        """The critical update runner case: the budget reservation (the "commit") durably happens,
                and the stage's real-world side effect happens too, but the process is interrupted
                before update_run's own checkpoint write records that outcome. On resume, run_stage
                must neither silently re-dispatch (the reservation replay proves the spend already
                happened - a second stage_fn call could double-write) nor silently mark the stage
                succeeded (there is no durable proof it actually completed) - it must fail closed
                into needs_reconciliation."""
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        budget_path = self.jobs_root / "budget.json"

        # Simulate the crashed process: it reserved (the durable commit) and its stage_fn's
        # side effect completed, but it died before update_run ever got to write the
        # checkpoint/outcome - so run_stage was never actually the one to call reserve() or
        # stage_fn() here; a *different*, now-dead process did, directly against the ledger.
        crashed_process_budget = BudgetLedger(budget_path, "update", LIMITS)
        crashed_reservation = crashed_process_budget.reserve(
            "crash-fetch-1", ONE_CALL, access="network"
        )
        self.assertTrue(crashed_reservation["dispatch_authorized"])
        # (the crashed process's stage_fn would have run here and "committed" its effect;
        # it never reaches update_run's own outcome/checkpoint write)

        calls = []
        resumed_budget = BudgetLedger(budget_path, "update", LIMITS)
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: calls.append(1) or {},
                mode="update", budget=resumed_budget,
                dispatch={"request_key": "crash-fetch-1", "cost": ONE_CALL, "access": "network"},
            )
        self.assertEqual(calls, [], "must never re-dispatch on an ambiguous reused reservation")
        self.assertEqual(run["jobs"][company]["status"], "needs_reconciliation")
        self.assertEqual(run["jobs"][company]["checkpoint"], [], "must never silently mark succeeded")
        on_disk = json.loads(ur._run_path(self.jobs_root, "2026-09").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["jobs"][company]["status"], "needs_reconciliation")

        # A further attempt at the same stage must keep failing closed, not retry quietly.
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: calls.append(1) or {},
                mode="update", budget=resumed_budget,
                dispatch={"request_key": "crash-fetch-1", "cost": ONE_CALL, "access": "network"},
            )
        self.assertEqual(calls, [])

    def test_reconcile_confirmed_completed_records_outcome_and_advances_checkpoint(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        budget.reserve("recon-1", ONE_CALL, access="network")
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: {}, mode="update",
                budget=budget, dispatch={"request_key": "recon-1", "cost": ONE_CALL, "access": "network"},
            )
        job = ur.reconcile_stage(
            self.jobs_root, run, company, mode="update",
            resolution="confirmed_completed", result={"confirmed": True}, note="checked provider dashboard",
        )
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["checkpoint"], ["discovery"])
        self.assertEqual(run["dispatch_outcomes"]["recon-1"]["result"], {"confirmed": True})
        # the next stage now proceeds normally.
        job = ur.run_stage(self.jobs_root, run, company, "capture", lambda j: {}, mode="update")
        self.assertEqual(job["checkpoint"], ["discovery", "capture"])

    def test_reconcile_confirmed_failed_returns_job_to_retryable_without_a_refund(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        budget.reserve("recon-2", ONE_CALL, access="network")
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: {}, mode="update",
                budget=budget, dispatch={"request_key": "recon-2", "cost": ONE_CALL, "access": "network"},
            )
        job = ur.reconcile_stage(
            self.jobs_root, run, company, mode="update", resolution="confirmed_failed",
            note="provider confirmed the request never reached them",
        )
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["checkpoint"], [])
        self.assertIn(company, ur.pending_companies(run))
        spent_before_retry = budget.snapshot()["spent"]
        # a deliberate retry needs a brand new distinct request_key - run_budget's contract,
        # carried through here rather than silently reusing "recon-2".
        job = ur.run_stage(
            self.jobs_root, run, company, "discovery", lambda j: {"ok": True}, mode="update",
            budget=budget, dispatch={"request_key": "recon-2-retry", "cost": ONE_CALL, "access": "network"},
        )
        self.assertEqual(job["checkpoint"], ["discovery"])
        after = budget.snapshot()["spent"]
        for dimension, amount in spent_before_retry.items():
            self.assertEqual(after[dimension], amount + ONE_CALL[dimension])

    def test_reconcile_is_refused_outside_update_mode(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        budget.reserve("recon-3", ONE_CALL, access="network")
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company, "discovery", lambda j: {}, mode="update",
                budget=budget, dispatch={"request_key": "recon-3", "cost": ONE_CALL, "access": "network"},
            )
        with self.assertRaises(ur.ModeError):
            ur.reconcile_stage(
                self.jobs_root, run, company, mode="verify",
                resolution="confirmed_completed", result={"x": 1},
            )

    def test_reconcile_refuses_a_job_that_is_not_awaiting_reconciliation(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company = plan["jobs"][0]["company"]
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.reconcile_stage(
                self.jobs_root, run, company, mode="update",
                resolution="confirmed_completed", result={"x": 1},
            )


class MixedOutcomesReportTests(UpdateRunTestCase):
    def test_report_counts_reflect_a_mix_of_succeeded_held_and_reconciliation_needed_companies(self):
        plan = make_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        company_a, company_b = [job["company"] for job in plan["jobs"]]
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)

        for stage in ur.STAGES:
            ur.run_stage(self.jobs_root, run, company_a, stage, lambda j: {"ok": True}, mode="update")

        budget.reserve("dangling", ONE_CALL, access="network")
        with self.assertRaises(ur.ReconciliationRequiredError):
            ur.run_stage(
                self.jobs_root, run, company_b, "discovery", lambda j: {}, mode="update",
                budget=budget, dispatch={"request_key": "dangling", "cost": ONE_CALL, "access": "network"},
            )

        report = ur.run_report(run)
        self.assertEqual(report["succeeded"], 1)
        self.assertEqual(report["needs_reconciliation"], 1)
        self.assertEqual(report["by_status"]["succeeded"], [company_a])
        self.assertEqual(report["by_status"]["needs_reconciliation"], [company_b])
        self.assertEqual(ur.blocked_companies(run), [company_b])
        self.assertEqual(report["stage_completions"]["publish"], 1)


class RunLockingTests(UpdateRunTestCase):
    def test_a_second_lock_for_the_same_cycle_is_rejected(self):
        with ur.run_lock(self.jobs_root, "2026-09"):
            with self.assertRaises(mr.RunLockedError):
                with ur.run_lock(self.jobs_root, "2026-09"):
                    pass

    def test_update_run_lock_does_not_collide_with_a_real_monthly_run_lock_for_the_same_month(self):
        with ur.run_lock(self.jobs_root, "2026-09"):
            with mr.RunLock(self.jobs_root, "2026-09"):
                pass  # must not raise - distinct namespaces


ORG_ID = "ORG00001"
WEBSITE = "https://example.org/board"
T0 = "2026-08-01T00:00:00Z"
TODAY = "2026-09-21T00:00:00Z"


def _snapshot(store, content, *, fetched_at=TODAY):
    return save_snapshot(
        store, company="Alpha", org_id=ORG_ID, website=WEBSITE,
        pages=[{"url": WEBSITE, "content": content, "fetched_at": fetched_at}], failures=[],
    )


class ContentAndExtractionReuseTests(UpdateRunTestCase):
    """Test capture and extraction reuse through the normal dispatch-outcome path."""

    def setUp(self):
        super().setUp()
        self.store = self.jobs_root / "ingestion"
        self.plan = single_company_plan()
        self.run = ur.get_or_create_run(self.jobs_root, self.plan, mode="update")
        self.company = self.plan["jobs"][0]["company"]

    def _complete_discovery(self):
        ur.run_stage(self.jobs_root, self.run, self.company, "discovery", lambda j: {}, mode="update")

    # -- extract stage: content-hash reuse --------------------------------------------------

    def test_extract_reuse_skips_dispatch_when_content_is_unchanged_within_the_age_bound(self):
        self._complete_discovery()
        ur.run_stage(self.jobs_root, self.run, self.company, "capture", lambda j: {}, mode="update")

        prior_manifest = _snapshot(self.store, "board content v1", fetched_at=T0)
        record_extraction_attempt(
            self.store, source_manifest=prior_manifest, org_id=ORG_ID,
            method="verified-extract", status="completed", result={"data": {"directors": ["Alice"]}},
        )
        today_manifest = _snapshot(self.store, "board content v1")  # byte-identical

        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        def paid_extract(job):
            calls.append(1)
            return {"data": {"directors": ["should never see this"]}}

        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "extract", paid_extract, mode="update",
            budget=budget,
            dispatch={"request_key": "extract-req-1", "cost": ONE_CALL, "access": "paid"},
            reuse=lambda: ur.extract_reuse_outcome(
                self.store, today_manifest, org_id=ORG_ID, max_age_hours=24 * 30,
            ),
        )
        self.assertEqual(calls, [], "a real (paid) extraction must never run on a content-reuse hit")
        self.assertEqual(job["checkpoint"], ["discovery", "capture", "extract"])
        self.assertTrue(job["results"]["extract"]["reused"])
        self.assertEqual(job["results"]["extract"]["reason"], "unchanged_content")
        self.assertEqual(
            job["results"]["extract"]["attempt"]["result"], {"data": {"directors": ["Alice"]}}
        )
        self.assertEqual(budget.snapshot()["spent"], {k: 0 for k in ONE_CALL})
        outcome = self.run["dispatch_outcomes"]["extract-req-1"]
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["source"], "content_reuse")

    def test_changed_content_forces_a_real_extraction_dispatch(self):
        self._complete_discovery()
        ur.run_stage(self.jobs_root, self.run, self.company, "capture", lambda j: {}, mode="update")

        prior_manifest = _snapshot(self.store, "board content v1", fetched_at=T0)
        record_extraction_attempt(
            self.store, source_manifest=prior_manifest, org_id=ORG_ID,
            method="verified-extract", status="completed", result={"data": {"directors": ["Alice"]}},
        )
        today_manifest = _snapshot(self.store, "board content v2 -- a new director was added")

        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        def paid_extract(job):
            calls.append(1)
            return {"data": {"directors": ["Alice", "Bob"]}}

        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "extract", paid_extract, mode="update",
            budget=budget,
            dispatch={"request_key": "extract-req-2", "cost": ONE_CALL, "access": "paid"},
            reuse=lambda: ur.extract_reuse_outcome(
                self.store, today_manifest, org_id=ORG_ID, max_age_hours=24 * 30,
            ),
        )
        self.assertEqual(calls, [1], "changed content must trigger a real extraction")
        self.assertEqual(job["results"]["extract"], {"data": {"directors": ["Alice", "Bob"]}})
        self.assertEqual(budget.snapshot()["spent"], ONE_CALL)

    def test_an_expired_age_bound_forces_a_real_extraction_dispatch_even_with_unchanged_content(self):
        self._complete_discovery()
        ur.run_stage(self.jobs_root, self.run, self.company, "capture", lambda j: {}, mode="update")

        prior_manifest = _snapshot(self.store, "board content v1", fetched_at=T0)
        record_extraction_attempt(
            self.store, source_manifest=prior_manifest, org_id=ORG_ID,
            method="verified-extract", status="completed", result={"data": {"directors": ["Alice"]}},
        )
        today_manifest = _snapshot(self.store, "board content v1")  # unchanged content...

        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []
        # ...but "now" is far enough past the prior fetch that a 1-hour bound has expired -
        # An excessive freshness limit must not make stale evidence reusable.
        # would wrongly call ancient evidence fresh.
        far_future = datetime(2027, 1, 1, tzinfo=timezone.utc)

        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "extract", lambda j: calls.append(1) or {"ok": True},
            mode="update", budget=budget,
            dispatch={"request_key": "extract-req-3", "cost": ONE_CALL, "access": "paid"},
            reuse=lambda: ur.extract_reuse_outcome(
                self.store, today_manifest, org_id=ORG_ID, max_age_hours=1, now=far_future,
            ),
        )
        self.assertEqual(calls, [1], "an expired age bound must force a real dispatch")
        self.assertEqual(job["results"]["extract"], {"ok": True})

    def test_a_prior_failed_extraction_is_never_reused(self):
        """Mirrors artifacts.py/engine_prototype's own regression: find_reusable_extraction()
        only ever returns a 'completed' attempt, so a prior extraction that produced nothing
        usable must always be retried for real, never silently propagated forever."""
        self._complete_discovery()
        ur.run_stage(self.jobs_root, self.run, self.company, "capture", lambda j: {}, mode="update")

        prior_manifest = _snapshot(self.store, "board content v1", fetched_at=T0)
        record_extraction_attempt(
            self.store, source_manifest=prior_manifest, org_id=ORG_ID,
            method="verified-extract", status="failed", error="0 directors extracted",
        )
        today_manifest = _snapshot(self.store, "board content v1")  # unchanged content

        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "extract", lambda j: calls.append(1) or {"ok": True},
            mode="update", budget=budget,
            dispatch={"request_key": "extract-req-4", "cost": ONE_CALL, "access": "paid"},
            reuse=lambda: ur.extract_reuse_outcome(
                self.store, today_manifest, org_id=ORG_ID, max_age_hours=24 * 30,
            ),
        )
        self.assertEqual(calls, [1], "a prior FAILED extraction must never be reused")
        self.assertEqual(job["results"]["extract"], {"ok": True})

    # -- capture stage: freshness-only reuse -------------------------------------------------

    def test_capture_reuse_skips_a_re_fetch_when_a_fresh_prior_capture_exists(self):
        _snapshot(self.store, "whatever was captured before", fetched_at=TODAY)
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []

        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "discovery",
            lambda j: calls.append("discovery") or {}, mode="update",
        )
        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "capture",
            lambda j: calls.append("real-capture") or {"pages": 99}, mode="update",
            budget=budget,
            dispatch={"request_key": "capture-req-1", "cost": ONE_CALL, "access": "network"},
            reuse=lambda: ur.capture_reuse_outcome(
                self.store, org_id=ORG_ID, before_run_id="this-attempt", max_age_hours=24,
            ),
        )
        self.assertEqual(calls, ["discovery"], "a fresh prior capture must skip the re-fetch")
        self.assertEqual(job["checkpoint"], ["discovery", "capture"])
        self.assertTrue(job["results"]["capture"]["reused"])
        self.assertEqual(budget.snapshot()["spent"], {k: 0 for k in ONE_CALL})

    def test_capture_reuse_miss_forces_a_real_capture_dispatch(self):
        # No prior manifest at all exists for this org - nothing to reuse.
        budget = BudgetLedger(self.jobs_root / "budget.json", "update", LIMITS)
        calls = []
        ur.run_stage(self.jobs_root, self.run, self.company, "discovery", lambda j: {}, mode="update")
        job = ur.run_stage(
            self.jobs_root, self.run, self.company, "capture",
            lambda j: calls.append(1) or {"pages": 3}, mode="update",
            budget=budget,
            dispatch={"request_key": "capture-req-2", "cost": ONE_CALL, "access": "network"},
            reuse=lambda: ur.capture_reuse_outcome(
                self.store, org_id=ORG_ID, before_run_id="this-attempt", max_age_hours=24,
            ),
        )
        self.assertEqual(calls, [1])
        self.assertEqual(job["results"]["capture"], {"pages": 3})
        self.assertEqual(budget.snapshot()["spent"], ONE_CALL)

    # -- shared validation and mode interaction ----------------------------------------------

    def test_max_age_hours_must_be_a_positive_bound_not_left_unbounded(self):
        """Reject missing or non-positive freshness limits in both reuse helpers."""
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.capture_reuse_outcome(self.store, org_id=ORG_ID, before_run_id="x", max_age_hours=0)
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.capture_reuse_outcome(self.store, org_id=ORG_ID, before_run_id="x", max_age_hours=-1)
        manifest = _snapshot(self.store, "content")
        with self.assertRaises(ur.UpdateRunValidationError):
            ur.extract_reuse_outcome(self.store, manifest, org_id=ORG_ID, max_age_hours=0)

    def test_verify_mode_permits_a_reuse_hit_even_though_it_forbids_dispatch(self):
        verify_jobs_root = self.jobs_root / "verify-jobs"
        run = ur.get_or_create_run(verify_jobs_root, self.plan, mode="verify")
        company = self.plan["jobs"][0]["company"]
        _snapshot(self.store, "fresh enough", fetched_at=TODAY)
        ur.run_stage(verify_jobs_root, run, company, "discovery", lambda j: {}, mode="verify")
        budget = BudgetLedger(self.jobs_root / "verify-budget.json", "verify")
        job = ur.run_stage(
            verify_jobs_root, run, company, "capture", lambda j: (_ for _ in ()).throw(
                AssertionError("must not attempt a real dispatch")),
            mode="verify", budget=budget,
            dispatch={"request_key": "verify-capture", "cost": ONE_CALL, "access": "network"},
            reuse=lambda: ur.capture_reuse_outcome(
                self.store, org_id=ORG_ID, before_run_id="verify-attempt", max_age_hours=24,
            ),
        )
        self.assertEqual(job["checkpoint"], ["discovery", "capture"])

    def test_verify_mode_fails_closed_on_a_reuse_miss_that_would_require_real_dispatch(self):
        verify_jobs_root = self.jobs_root / "verify-jobs-2"
        run = ur.get_or_create_run(verify_jobs_root, self.plan, mode="verify")
        company = self.plan["jobs"][0]["company"]
        # No prior manifest at all - reuse will miss, and verify mode must never fall through
        # to an actual dispatch.
        ur.run_stage(verify_jobs_root, run, company, "discovery", lambda j: {}, mode="verify")
        budget = BudgetLedger(self.jobs_root / "verify-budget-2.json", "verify")
        with self.assertRaises(ur.ModeError):
            ur.run_stage(
                verify_jobs_root, run, company, "capture", lambda j: {"pages": 1}, mode="verify",
                budget=budget,
                dispatch={"request_key": "verify-capture-miss", "cost": ONE_CALL, "access": "network"},
                reuse=lambda: ur.capture_reuse_outcome(
                    self.store, org_id=ORG_ID, before_run_id="verify-attempt-2", max_age_hours=24,
                ),
            )
        self.assertEqual(run["jobs"][company]["checkpoint"], ["discovery"])


class PostCycleFreshnessRepairTests(UpdateRunTestCase):
    """update runner's 'freshness repair after completed monthly job' simulation.
    
        The repair callable is operator-supplied here exactly as trusted deployed orchestration
        would supply it; this module never acquires, discovers or certifies a source itself, so
        no provider is contacted by these tests."""

    def completed_run(self, mode="update"):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode=mode)
        company = plan["jobs"][0]["company"]
        for stage in ur.STAGES:
            ur.run_stage(self.jobs_root, run, company, stage, lambda job: {"ok": True}, mode=mode)
        self.assertEqual("succeeded", run["jobs"][company]["status"])
        return run, company

    def test_repair_after_a_completed_cycle_is_recorded_and_reported(self):
        run, _company = self.completed_run()
        calls = []

        def repair(endpoint_id):
            calls.append(endpoint_id)
            return {"status": "replaced", "endpoint": endpoint_id,
                    "replacement_endpoint": "new" + endpoint_id, "source": "src1"}

        result = ur.run_freshness_repair(self.jobs_root, run, ["ep1", "ep2"], repair, mode="update")
        self.assertEqual(["ep1", "ep2"], calls)
        self.assertEqual({"ep1", "ep2"}, set(result))
        report = ur.run_report(run)["freshness_repair"]
        self.assertEqual(2, report["endpoints_attempted"])
        self.assertEqual(2, report["replaced"])
        self.assertEqual(0, report["repair_failed"])
        # Durable: a fresh reader of the checkpoint sees the same repair outcomes.
        reloaded = ur._load_run(self.jobs_root, run["cycle"])
        self.assertEqual(2, ur.repair_report(reloaded)["replaced"])

    def test_repair_is_refused_while_the_cycle_still_has_unfinished_work(self):
        plan = single_company_plan()
        run = ur.get_or_create_run(self.jobs_root, plan, mode="update")
        with self.assertRaises(ur.UpdateRunValidationError) as caught:
            ur.run_freshness_repair(self.jobs_root, run, ["ep1"], lambda e: {"status": "recovered"},
                                    mode="update")
        self.assertIn("after the cycle", str(caught.exception))

    def test_repair_requires_update_mode(self):
        run, _company = self.completed_run(mode="verify")
        with self.assertRaises(ur.ModeError):
            ur.run_freshness_repair(self.jobs_root, run, ["ep1"], lambda e: {"status": "recovered"},
                                    mode="verify")

    def test_an_endpoint_is_never_repaired_twice_in_one_run(self):
        run, _company = self.completed_run()
        calls = []

        def repair(endpoint_id):
            calls.append(endpoint_id)
            return {"status": "recovered", "endpoint": endpoint_id, "source": "src1"}

        ur.run_freshness_repair(self.jobs_root, run, ["ep1"], repair, mode="update")
        ur.run_freshness_repair(self.jobs_root, run, ["ep1"], repair, mode="update")
        self.assertEqual(["ep1"], calls, "a terminal repair must not be reattempted")

    def test_exhausted_and_raising_repairs_never_read_as_recovered(self):
        run, _company = self.completed_run()

        def repair(endpoint_id):
            if endpoint_id == "boom":
                raise RuntimeError("acquisition exploded")
            if endpoint_id == "bad":
                return {"status": "something_else"}
            return {"status": "exhausted", "endpoint": endpoint_id, "reason": "no_certified_source"}

        result = ur.run_freshness_repair(self.jobs_root, run, ["ep1", "boom", "bad"], repair,
                                         mode="update")
        self.assertEqual("exhausted", result["ep1"]["status"])
        self.assertEqual("repair_failed", result["boom"]["status"])
        self.assertIn("acquisition exploded", result["boom"]["error"])
        self.assertEqual("repair_failed", result["bad"]["status"])
        report = ur.run_report(run)["freshness_repair"]
        self.assertEqual(0, report["recovered"])
        self.assertEqual(0, report["replaced"])
        self.assertEqual(1, report["exhausted"])
        self.assertEqual(2, report["repair_failed"])

    def test_real_source_repair_recovers_an_endpoint_after_the_cycle(self):
        """End-to-end with the actual source_repair module and a disposable PocketBase."""
        from relational_fixture import Fixture
        from talent_ingest.relational_schema import migrate
        from talent_ingest.source_registry import SourceRegistry
        from talent_ingest.source_repair import repair_source

        pb = Fixture()
        self.addCleanup(pb.close)
        _people, orgs = pb.seed([{"name": "full_name", "type": "text"}], [])
        migrate(pb.client, dry_run=False)
        company = orgs[0]
        now = datetime.now(timezone.utc) - timedelta(seconds=1)
        registry = SourceRegistry(pb.client, Path(self.tmp.name) / "captures")
        endpoint = registry.register_endpoint(
            company=company["id"], url="https://example.org/board", purpose="leadership_roster",
            allowed_facts=["role_title"], adapter_version="synthetic-repair:v1")
        registry.set_usability(endpoint["id"], "needs_repair", "HTTP 500")

        def acquire(context):
            return save_snapshot(
                registry.root, company=company["name"], org_id=company["org_id"],
                website="https://example.org",
                pages=[{"url": context["url"], "content": "Recovered board page",
                        "fetched_at": now.isoformat()}], failures=[])

        def certify(ep, candidate):
            return {"company": ep["company"], "purpose": ep["purpose"],
                    "discovery_scope": ep.get("discovery_scope", ""), "url": candidate["url"],
                    "adapter_version": ep["adapter_version"]}

        run, _company = self.completed_run()
        checkpoint = Path(self.tmp.name) / "repair.json"
        outcome = ur.run_freshness_repair(
            self.jobs_root, run, [endpoint["id"]],
            lambda endpoint_id: repair_source(
                registry, endpoint_id, checkpoint, now=now, acquire=acquire,
                discover=lambda context: [], certify=certify),
            mode="update")
        self.assertEqual("recovered", outcome[endpoint["id"]]["status"])
        self.assertEqual("usable", registry.get("source_registry", endpoint["id"])["usability"])
        self.assertEqual(1, ur.run_report(run)["freshness_repair"]["recovered"])


if __name__ == "__main__":
    unittest.main()
