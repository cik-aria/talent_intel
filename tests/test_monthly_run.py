"""Unit tests for talent_ingest.monthly_run - the job-queue primitives behind
scripts/monthly_scan.py: idempotent one-run-per-month creation, atomic run-locking, resumable
progress, and bounded per-company retries. Pure filesystem/JSON - no network, no PocketBase, no
real fetch of any kind; job_fn is always a test-controlled stub."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from talent_ingest import monthly_run as mr


def company(org_id, name="Example Bhd", website="https://example.org"):
    return {"org_id": org_id, "company": name, "website": website}


class GetOrCreateRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs_root = Path(self.tmp.name)

    def test_creates_one_job_per_company(self):
        run = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")
        self.assertEqual(set(run["jobs"]), {"ORG1", "ORG2"})
        self.assertEqual(run["jobs"]["ORG1"]["status"], "queued")

    def test_duplicate_org_id_collapses_to_one_job(self):
        run = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG1")], month="2026-09")
        self.assertEqual(len(run["jobs"]), 1)

    def test_a_second_call_for_the_same_month_returns_the_existing_run_unchanged(self):
        """This is what makes 'running the timer twice produces one logical monthly run' true -
        no special dedup needed at the call site."""
        first = mr.get_or_create_run(self.jobs_root, [company("ORG1")], month="2026-09")
        second = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(set(second["jobs"]), {"ORG1"}, "a new company must not retroactively join this month's fixed run")

    def test_a_different_month_gets_a_distinct_run(self):
        """New month is distinct from retrying the previous month's run."""
        sept = mr.get_or_create_run(self.jobs_root, [company("ORG1")], month="2026-09")
        oct_ = mr.get_or_create_run(self.jobs_root, [company("ORG1")], month="2026-10")
        self.assertNotEqual(sept["run_id"], oct_["run_id"])


    def test_a_job_left_running_by_a_crashed_process_is_requeued_on_reload(self):
        """RunLock guarantees only one process holds a month's run at a time, so a 'running' job
        seen when the run is reloaded can only be a crash leftover - it must become pending again,
        not stuck forever (pending_jobs excludes 'running')."""
        run = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")
        run['jobs']['ORG1']['status'] = 'running'
        mr._save_run(self.jobs_root, run)
        reloaded = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")
        self.assertEqual(reloaded['jobs']['ORG1']['status'], 'queued')
        self.assertIn('ORG1', {j['org_id'] for j in mr.pending_jobs(reloaded)})


class RunLocking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs_root = Path(self.tmp.name)

    def test_a_second_lock_attempt_for_the_same_month_is_rejected(self):
        with mr.RunLock(self.jobs_root, "2026-09"):
            with self.assertRaises(mr.RunLockedError):
                with mr.RunLock(self.jobs_root, "2026-09"):
                    pass

    def test_the_lock_is_released_on_normal_exit_and_can_be_reacquired(self):
        with mr.RunLock(self.jobs_root, "2026-09"):
            pass
        with mr.RunLock(self.jobs_root, "2026-09"):
            pass  # must not raise - the first lock released cleanly

    def test_the_lock_is_released_even_if_the_body_raises(self):
        with self.assertRaises(ValueError):
            with mr.RunLock(self.jobs_root, "2026-09"):
                raise ValueError("boom")
        with mr.RunLock(self.jobs_root, "2026-09"):
            pass  # must not raise - a crash inside the lock must not leave it stuck forever

    def test_different_months_do_not_contend_for_the_same_lock(self):
        with mr.RunLock(self.jobs_root, "2026-09"):
            with mr.RunLock(self.jobs_root, "2026-10"):
                pass  # must not raise


class JobExecutionAndResumability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs_root = Path(self.tmp.name)
        self.run = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")

    def test_a_successful_job_is_marked_succeeded_with_its_result_recorded(self):
        job = mr.run_job(self.jobs_root, self.run, "ORG1", lambda j: {"pages": 3})
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["result"], {"pages": 3})
        self.assertIsNone(job["last_error"])

    def test_pending_jobs_excludes_succeeded_ones(self):
        mr.run_job(self.jobs_root, self.run, "ORG1", lambda j: {"ok": True})
        pending = {j["org_id"] for j in mr.pending_jobs(self.run)}
        self.assertEqual(pending, {"ORG2"})

    def test_a_failure_within_the_attempt_budget_is_retryable_not_terminal(self):
        job = mr.run_job(self.jobs_root, self.run, "ORG1",
                         lambda j: (_ for _ in ()).throw(RuntimeError("transient")),
                         max_attempts=3)
        self.assertEqual(job["status"], "failed_retryable")
        self.assertEqual(job["attempts"], 1)
        self.assertIn("transient", job["last_error"])
        self.assertIn("ORG1", {j["org_id"] for j in mr.pending_jobs(self.run)},
                      "a retryable failure must still be pending")

    def test_exhausting_the_attempt_budget_marks_the_job_failed_terminal(self):
        def always_fails(j):
            raise RuntimeError("nope")
        for _ in range(3):
            job = mr.run_job(self.jobs_root, self.run, "ORG1", always_fails, max_attempts=3)
        self.assertEqual(job["status"], "failed_terminal")
        self.assertNotIn("ORG1", {j["org_id"] for j in mr.pending_jobs(self.run)},
                         "a terminally failed job must never be retried again")

    def test_a_retry_that_eventually_succeeds_clears_the_error(self):
        calls = {"n": 0}
        def flaky(j):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("first attempt fails")
            return {"ok": True}
        mr.run_job(self.jobs_root, self.run, "ORG1", flaky, max_attempts=3)
        job = mr.run_job(self.jobs_root, self.run, "ORG1", flaky, max_attempts=3)
        self.assertEqual(job["status"], "succeeded")
        self.assertIsNone(job["last_error"])

    def test_the_run_is_persisted_to_disk_after_every_job_not_just_at_the_end(self):
        """A crash mid-run must lose at most the one in-flight job, never prior progress."""
        mr.run_job(self.jobs_root, self.run, "ORG1", lambda j: {"ok": True})
        reloaded = json.loads(mr._run_path(self.jobs_root, "2026-09").read_text(encoding="utf-8"))
        self.assertEqual(reloaded["jobs"]["ORG1"]["status"], "succeeded")
        self.assertEqual(reloaded["jobs"]["ORG2"]["status"], "queued")

    def test_a_fresh_process_reloading_the_run_resumes_only_unfinished_jobs(self):
        """Simulates a restart: get_or_create_run against the same month returns the
        already-mutated run from disk, and pending_jobs correctly excludes what already
        succeeded."""
        mr.run_job(self.jobs_root, self.run, "ORG1", lambda j: {"ok": True})
        resumed = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2")], month="2026-09")
        pending = {j["org_id"] for j in mr.pending_jobs(resumed)}
        self.assertEqual(pending, {"ORG2"})


class MonthlyReportContent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs_root = Path(self.tmp.name)

    def test_report_counts_match_job_outcomes(self):
        run = mr.get_or_create_run(self.jobs_root, [company("ORG1"), company("ORG2"), company("ORG3")],
                                   month="2026-09")
        mr.run_job(self.jobs_root, run, "ORG1", lambda j: {"ok": True})
        mr.run_job(self.jobs_root, run, "ORG2", lambda j: (_ for _ in ()).throw(RuntimeError("x")),
                  max_attempts=1)
        report = mr.monthly_report(run)
        self.assertEqual(report["total_companies"], 3)
        self.assertEqual(report["succeeded"], 1)
        self.assertEqual(report["failed_terminal"], 1)
        self.assertEqual(report["pending"], 1)
        self.assertEqual(report["by_status"]["succeeded"], ["ORG1"])


class MonthKey(unittest.TestCase):
    def test_month_key_format(self):
        now = datetime(2026, 9, 15, 3, tzinfo=timezone.utc)
        self.assertEqual(mr.month_key(now), "2026-09")


if __name__ == "__main__":
    unittest.main()
