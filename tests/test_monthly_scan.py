"""Unit tests for scripts/monthly_scan.py's orchestration logic (main()). Only the three
external seams are mocked -- refresh_pb_cache, load_active_companies, scan_one_company --
each already has its own real implementation exercised elsewhere (talent_ingest.cli's
refresh-db-cache, bulk_scrape_rosters.process_one/process_cimb, talent_ingest.pocketbase).
No network, no PocketBase, no Firecrawl."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts import monthly_scan as ms
from talent_ingest.monthly_run import RunLock


def company(org_id, name="Example Bhd", website="https://example.org"):
    return {"org_id": org_id, "company": name, "website": website, "leadership_url": ""}


class MonthlyScanMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        jobs_root_patch = patch.object(ms, "JOBS_ROOT", Path(self.tmp.name))
        jobs_root_patch.start()
        self.addCleanup(jobs_root_patch.stop)
        env_patch = patch.dict("os.environ", {"FIRECRAWL_API_KEY": "test-key"})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_missing_fc_key_exits_1_before_touching_anything(self):
        with patch.dict("os.environ", {}, clear=True):
            with patch.object(ms, "refresh_pb_cache") as refresh, \
                 patch.object(ms, "load_active_companies") as load:
                self.assertEqual(ms.main([]), 1)
        refresh.assert_not_called()
        load.assert_not_called()

    def test_dry_run_does_not_acquire_lock_or_refresh(self):
        with patch.object(ms, "refresh_pb_cache") as refresh, \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1")]) as load:
            self.assertEqual(ms.main(["--dry-run"]), 0)
        refresh.assert_not_called()
        load.assert_called_once()

    def test_full_run_refreshes_before_loading_companies(self):
        calls = []
        def fake_refresh():
            calls.append("refresh")
        def fake_load():
            calls.append("load")
            return [company("ORG1")]
        with patch.object(ms, "refresh_pb_cache", side_effect=fake_refresh), \
             patch.object(ms, "load_active_companies", side_effect=fake_load), \
             patch.object(ms, "scan_one_company", return_value={"status": "fetched"}):
            rc = ms.main(["--month", "2026-09"])
        self.assertEqual(calls, ["refresh", "load"])
        self.assertEqual(rc, 0)

    def test_full_run_succeeds_end_to_end(self):
        with patch.object(ms, "refresh_pb_cache"), \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1"), company("ORG2")]), \
             patch.object(ms, "scan_one_company", return_value={"status": "fetched"}):
            rc = ms.main(["--month", "2026-09"])
        self.assertEqual(rc, 0)

    def test_a_terminally_failed_job_produces_exit_code_3(self):
        with patch.object(ms, "refresh_pb_cache"), \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1")]), \
             patch.object(ms, "scan_one_company", side_effect=RuntimeError("fetch broke")):
            rc = ms.main(["--month", "2026-09", "--max-attempts", "1"])
        self.assertEqual(rc, 3)

    def test_lock_contention_returns_exit_2_and_never_calls_refresh(self):
        with RunLock(ms.JOBS_ROOT, "2026-09"):
            with patch.object(ms, "refresh_pb_cache") as refresh:
                rc = ms.main(["--month", "2026-09"])
        self.assertEqual(rc, 2)
        refresh.assert_not_called()

    def test_refresh_failure_returns_exit_1_and_releases_the_lock(self):
        with patch.object(ms, "refresh_pb_cache", side_effect=RuntimeError("refresh-db-cache failed")):
            rc = ms.main(["--month", "2026-09"])
        self.assertEqual(rc, 1)
        with RunLock(ms.JOBS_ROOT, "2026-09"):
            pass  # must not raise - the failed run must not leave the lock held

    def test_a_second_invocation_for_the_same_month_resumes_rather_than_redoing_work(self):
        succeeded_first_time = []
        def scan(job, month):
            succeeded_first_time.append(job["org_id"])
            return {"status": "fetched"}
        with patch.object(ms, "refresh_pb_cache"), \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1"), company("ORG2")]), \
             patch.object(ms, "scan_one_company", side_effect=scan):
            ms.main(["--month", "2026-09"])
        self.assertEqual(set(succeeded_first_time), {"ORG1", "ORG2"})

        second_run_calls = []
        def scan_again(job, month):
            second_run_calls.append(job["org_id"])
            return {"status": "fetched"}
        with patch.object(ms, "refresh_pb_cache"), \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1"), company("ORG2")]), \
             patch.object(ms, "scan_one_company", side_effect=scan_again):
            rc = ms.main(["--month", "2026-09"])
        self.assertEqual(rc, 0)
        self.assertEqual(second_run_calls, [], "both jobs already succeeded; nothing left to redo")

    def test_report_includes_reconciliation_summary(self):
        with patch.object(ms, "refresh_pb_cache"), \
             patch.object(ms, "load_active_companies", return_value=[company("ORG1")]), \
             patch.object(ms, "scan_one_company", return_value={"status": "fetched"}), \
             patch("builtins.print") as mock_print:
            ms.main(["--month", "2026-09"])
        printed = json.loads(mock_print.call_args[0][0])
        self.assertIn("reconciliation", printed)
        self.assertEqual(printed["reconciliation"]["not_reconciled_companies"], ["ORG1"])
        self.assertEqual(printed["reconciliation"]["reconciled_companies"], [])


class LoadActiveCompanies(unittest.TestCase):
    def test_skips_orgs_missing_org_id_name_or_website(self):
        fake_snapshot = {"collections": {"organisations": [
            {"org_id": "ORG1", "name": "Has Everything", "website": "https://a.example"},
            {"org_id": "ORG2", "name": "No Website"},
            {"name": "No Org Id", "website": "https://b.example"},
            {"org_id": "ORG3", "website": "https://c.example"},
        ]}}
        with patch("talent_ingest.pocketbase.load_snapshot", return_value=fake_snapshot):
            companies = ms.load_active_companies()
        self.assertEqual([c["org_id"] for c in companies], ["ORG1"])


class ScanOneCompany(unittest.TestCase):
    def test_a_non_fetched_status_is_raised_as_a_retryable_failure(self):
        with patch("scripts.bulk_scrape_rosters.process_one", return_value={"status": "failed"}):
            with self.assertRaises(RuntimeError):
                ms.scan_one_company({"org_id": "ORG1", "company": "X", "website": "https://x.example",
                                     "leadership_url": ""}, "2026-09")

    def test_a_non_fetched_cimb_status_never_reaches_reconciliation(self):
        with patch("scripts.bulk_scrape_rosters.process_cimb", return_value={"status": "failed"}), \
             patch.object(ms, "reconcile_cimb") as reconcile:
            with self.assertRaises(RuntimeError):
                ms.scan_one_company({"org_id": ms.CIMB_ORG_ID, "company": "CIMB",
                                     "website": "https://cimb.example", "leadership_url": ""}, "2026-09")
        reconcile.assert_not_called()

    def test_cimb_org_id_routes_to_process_cimb_and_reconciles(self):
        seen_args = []
        def fake_reconcile(meta, org_id, month):
            seen_args.append((dict(meta), org_id, month))
            return {"review_summary": {}}
        with patch("scripts.bulk_scrape_rosters.process_cimb",
                   return_value={"status": "fetched", "manifest": "m.json"}) as cimb, \
             patch("scripts.bulk_scrape_rosters.process_one") as one, \
             patch.object(ms, "reconcile_cimb", side_effect=fake_reconcile):
            meta = ms.scan_one_company({"org_id": ms.CIMB_ORG_ID, "company": "CIMB",
                                        "website": "https://cimb.example", "leadership_url": ""}, "2026-09")
        cimb.assert_called_once()
        one.assert_not_called()
        self.assertEqual(seen_args, [({"status": "fetched", "manifest": "m.json"}, ms.CIMB_ORG_ID, "2026-09")])
        self.assertIn("reconciliation", meta)

    def test_a_non_cimb_company_never_gets_a_reconciliation_key(self):
        with patch("scripts.bulk_scrape_rosters.process_one", return_value={"status": "fetched"}), \
             patch.object(ms, "reconcile_cimb") as reconcile:
            meta = ms.scan_one_company({"org_id": "ORG1", "company": "X", "website": "https://x.example",
                                        "leadership_url": ""}, "2026-09")
        reconcile.assert_not_called()
        self.assertNotIn("reconciliation", meta)


class ReconcileCimb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        jobs_root_patch = patch.object(ms, "JOBS_ROOT", Path(self.tmp.name))
        jobs_root_patch.start()
        self.addCleanup(jobs_root_patch.stop)

    def test_reconciliation_loads_without_human_decisions(self):
        with patch("talent_ingest.deterministic.extract", return_value={"attempt_path":"/x/attempt.json"}), \
             patch("talent_ingest.identity.review", return_value={"review_path":"/x/review.json","summary":{}}), \
             patch("talent_ingest.automated_etl.run",return_value={"status":"completed"}) as load:
            result=ms.reconcile_cimb({"manifest":"m.json"},ms.CIMB_ORG_ID,"2026-09")
        load.assert_called_once_with("/x/review.json")
        self.assertEqual(result['automatic_load']['status'],'completed')
        self.assertNotIn('decision_template_path',result)


class ReconciliationSummary(unittest.TestCase):
    def test_partitions_reconciled_from_not_reconciled_and_skips_unfinished_jobs(self):
        run = {"jobs": {
            "ORG00417": {"status": "succeeded", "org_id": "ORG00417",
                         "result": {"status": "fetched", "reconciliation": {"review_summary": {}}}},
            "ORG1": {"status": "succeeded", "org_id": "ORG1", "result": {"status": "fetched"}},
            "ORG2": {"status": "failed_terminal", "org_id": "ORG2", "result": None},
        }}
        summary = ms.reconciliation_summary(run)
        self.assertEqual(summary["reconciled_companies"], ["ORG00417"])
        self.assertEqual(summary["not_reconciled_companies"], ["ORG1"])


if __name__ == "__main__":
    unittest.main()
