import copy
import unittest
from datetime import datetime, timezone

from talent_ingest.monthly_due import DueValidationError, derive_monthly_due_statuses


AS_OF = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
COMPANIES = [
    {"id": "pb-alpha", "org_id": "ORG-A", "name": "Same Name", "website": "example.com"},
    {"id": "pb-beta", "org_id": "ORG-B", "name": "Same Name", "website": "example.com"},
    {"id": "pb-gamma", "org_id": "", "name": "Native"},
]


def derive(**overrides):
    values = dict(
        organisations=copy.deepcopy(COMPANIES),
        prior_successes=[],
        scan_exceptions=[],
        cycle="2026-09",
        as_of=AS_OF,
    )
    values.update(overrides)
    return derive_monthly_due_statuses(**values)


class MonthlyDueTests(unittest.TestCase):
    def test_thirty_day_boundary_and_never_scanned_company(self):
        decisions = derive(prior_successes=[
            {"company": "pb-alpha", "org_id": "ORG-A", "succeeded_at": "2026-08-24T12:00:00Z"},
            {"company": "pb-beta", "org_id": "ORG-B", "succeeded_at": "2026-08-24T12:00:01Z"},
        ])
        self.assertEqual(decisions, [
            {"company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09", "status": "due"},
            {"company": "pb-beta", "org_id": "ORG-B", "cycle": "2026-09", "status": "not_due"},
            {"company": "pb-gamma", "org_id": "", "cycle": "2026-09", "status": "due"},
        ])

    def test_current_cycle_failure_requires_retry_without_renewing_success(self):
        decisions = derive(
            prior_successes=[{"company": "pb-alpha", "org_id": "ORG-A", "succeeded_at": "2026-09-20T00:00:00Z"}],
            scan_exceptions=[{"company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09", "status": "failed", "event_at": "2026-09-21T00:00:00Z"}],
        )
        self.assertEqual(decisions[0]["status"], "due")

    def test_later_success_resolves_earlier_failure(self):
        decisions = derive(
            prior_successes=[{"company": "pb-alpha", "org_id": "ORG-A", "succeeded_at": "2026-09-22T00:00:00Z"}],
            scan_exceptions=[{
                "company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09",
                "status": "failed", "event_at": "2026-09-21T00:00:00Z",
            }],
        )
        self.assertEqual(decisions[0]["status"], "not_due")

    def test_exception_without_event_timestamp_fails_closed(self):
        with self.assertRaises(DueValidationError):
            derive(scan_exceptions=[{
                "company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09",
                "status": "failed",
            }])
    def test_explicit_hold_blocks_due_job_and_carries_reason(self):
        decisions = derive(scan_exceptions=[
            {"company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09", "status": "held", "reason": "identity_review", "event_at": "2026-09-22T00:00:00Z"},
        ])
        self.assertEqual(decisions[0], {
            "company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09",
            "status": "held", "reason": "identity_review",
        })

    def test_reordering_inputs_is_stable_and_names_do_not_join_records(self):
        success = {"company": "pb-alpha", "org_id": "ORG-A", "succeeded_at": "2026-09-20T00:00:00Z"}
        forward = derive(prior_successes=[success])
        reverse = derive(organisations=list(reversed(COMPANIES)), prior_successes=[success])
        self.assertEqual(forward, reverse)
        self.assertEqual([row["status"] for row in forward], ["not_due", "due", "due"])

    def test_duplicate_stale_unknown_or_malformed_inputs_fail_closed(self):
        success = {"company": "pb-alpha", "org_id": "ORG-A", "succeeded_at": "2026-09-01T00:00:00Z"}
        exception = {"company": "pb-alpha", "org_id": "ORG-A", "cycle": "2026-09", "status": "failed", "event_at": "2026-09-21T00:00:00Z"}
        cases = [
            dict(prior_successes=[success, success]),
            dict(scan_exceptions=[exception, exception]),
            dict(prior_successes=[{**success, "org_id": "OLD-A"}]),
            dict(prior_successes=[{**success, "company": "missing"}]),
            dict(prior_successes=[{**success, "succeeded_at": "2026-09-24T00:00:00Z"}]),
            dict(prior_successes=[{**success, "succeeded_at": "2026-09-01"}]),
            dict(scan_exceptions=[{**exception, "cycle": "2026-08"}]),
            dict(scan_exceptions=[{**exception, "status": "held"}]),
            dict(scan_exceptions=[{**exception, "status": []}]),
            dict(scan_exceptions=[{**exception, "event_at": "2026-08-31T23:00:00Z"}]),
            dict(scan_exceptions=[{**exception, "event_at": "2026-09-24T00:00:00Z"}]),
            dict(organisations=[COMPANIES[0], COMPANIES[0]]),
            dict(cycle="2026-08"),
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(DueValidationError):
                    derive(**overrides)


if __name__ == "__main__":
    unittest.main()
