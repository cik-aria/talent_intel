import copy
import unittest
from datetime import datetime, timezone

from talent_ingest.monthly_plan import build_monthly_scan_plan


AS_OF = datetime(2026, 9, 23, tzinfo=timezone.utc)
CONFIG = "a" * 64
ORGS = [
    {"id": "pb-alpha", "org_id": "ORG-A", "name": "Alpha", "scan_enabled": True},
    {"id": "pb-beta", "org_id": "ORG-B", "name": "Beta", "scan_enabled": True},
]
GROUPS = [
    {"id": "group-glc", "group_key": "glc", "selected": True},
    {"id": "group-state", "group_key": "state_glc", "selected": True},
]
MEMBERSHIPS = [
    {"id": "member-a-glc", "company": "pb-alpha", "group_key": "glc", "status": "verified"},
    {"id": "member-a-state", "company": "pb-alpha", "group_key": "state_glc", "status": "verified"},
    {"id": "member-b-glc", "company": "pb-beta", "group_key": "glc", "status": "verified"},
]
SOURCES = [
    {"id": "source-a", "company": "pb-alpha", "url": "https://example.com/a", "purpose": "board", "adapter_version": "v1", "usability": "usable"},
    {"id": "source-b", "company": "pb-beta", "url": "https://example.com/b", "purpose": "board", "adapter_version": "v1", "usability": "usable"},
]


def make_plan(**overrides):
    values = dict(
        organisations=copy.deepcopy(ORGS),
        coverage_memberships=copy.deepcopy(MEMBERSHIPS),
        coverage_groups=copy.deepcopy(GROUPS),
        source_registry=copy.deepcopy(SOURCES),
        due_statuses=[
            {"company": "pb-alpha", "org_id": "ORG-A", "status": "due", "cycle": "2026-09"},
            {"company": "pb-beta", "org_id": "ORG-B", "status": "not_due", "cycle": "2026-09"},
        ],
        cohort_lists=[{"group_key": "glc", "status": "complete"}],
        cycle="2026-09",
        as_of=AS_OF,
        config_sha256=CONFIG,
    )
    values.update(overrides)
    return build_monthly_scan_plan(**values)


class MonthlyPlanTests(unittest.TestCase):
    def test_overlap_produces_one_due_job_with_membership_provenance(self):
        plan = make_plan()
        self.assertEqual([job["company"] for job in plan["jobs"]], ["pb-alpha"])
        self.assertEqual(plan["jobs"][0]["groups"], ["glc", "state_glc"])
        self.assertEqual(plan["jobs"][0]["membership_ids"], ["member-a-glc", "member-a-state"])
        self.assertEqual(plan["not_due"], [{"company": "pb-beta", "groups": ["glc"]}])
        self.assertFalse(plan["network_performed"])
        self.assertFalse(plan["canonical_writes"])

    def test_missing_or_stale_identity_is_unresolved_and_not_scheduled(self):
        due = [
            {"company": "pb-alpha", "org_id": "OLD-A", "status": "due", "cycle": "2026-09"},
            {"company": "pb-gone", "org_id": "ORG-X", "status": "due", "cycle": "2026-09"},
        ]
        plan = make_plan(due_statuses=due)
        self.assertEqual(plan["jobs"], [])
        self.assertIn({"company": "pb-alpha", "reason": "stale_identity"}, plan["unresolved"])
        self.assertIn({"company": "pb-gone", "reason": "unknown_company"}, plan["unresolved"])
        self.assertIn({"company": "pb-beta", "reason": "missing_due_status"}, plan["unresolved"])

    def test_membership_without_pb_company_reference_is_unresolved(self):
        memberships = copy.deepcopy(MEMBERSHIPS)
        memberships.append({"id": "orphan-member", "group_key": "glc", "status": "verified"})
        plan = make_plan(coverage_memberships=memberships)
        self.assertIn({"company": "", "reason": "membership_missing_company_id"}, plan["unresolved"])
        self.assertEqual([job["company"] for job in plan["jobs"]], ["pb-alpha"])
    def test_missing_or_prior_cycle_due_decision_never_schedules_job(self):
        for decision in (
            dict(company="pb-alpha", org_id="ORG-A", status="due"),
            {"company": "pb-alpha", "org_id": "ORG-A", "status": "due", "cycle": "2026-08"},
        ):
            with self.subTest(decision=decision):
                plan = make_plan(due_statuses=[decision])
                self.assertEqual(plan["jobs"], [])
                self.assertIn({"company": "pb-alpha", "reason": "stale_due_cycle"}, plan["unresolved"])

    def test_no_selected_cohort_is_explicitly_unconfigured(self):
        groups = [{**row, "selected": False} for row in GROUPS]
        plan = make_plan(coverage_groups=groups)
        self.assertFalse(plan["discovery_complete"])
        self.assertEqual(plan["scope_status"], "not_configured")
        self.assertEqual(plan["jobs"], [])
    def test_reordered_inputs_keep_stable_plan(self):
        forward = make_plan()
        reverse = make_plan(
            organisations=list(reversed(ORGS)),
            coverage_memberships=list(reversed(MEMBERSHIPS)),
            coverage_groups=list(reversed(GROUPS)),
            source_registry=list(reversed(SOURCES)),
            due_statuses=list(reversed([
                {"company": "pb-alpha", "org_id": "ORG-A", "status": "due", "cycle": "2026-09"},
                {"company": "pb-beta", "org_id": "ORG-B", "status": "not_due", "cycle": "2026-09"},
            ])),
        )
        self.assertEqual(forward, reverse)

    def test_failed_or_incomplete_cohort_lists_never_propose_exits(self):
        plan = make_plan(cohort_lists=[
            {"group_key": "glc", "status": "failed"},
            {"group_key": "state_glc", "status": "incomplete"},
        ])
        self.assertFalse(plan["discovery_complete"])
        self.assertEqual(plan["exit_proposals"], [])
        self.assertEqual([item["status"] for item in plan["cohort_lists"]], ["failed", "incomplete"])

    def test_scan_disabled_and_no_source_are_held(self):
        orgs = copy.deepcopy(ORGS)
        orgs[0]["scan_enabled"] = False
        plan = make_plan(organisations=orgs, source_registry=SOURCES[:1], due_statuses=[
            {"company": "pb-alpha", "org_id": "ORG-A", "status": "due", "cycle": "2026-09"},
            {"company": "pb-beta", "org_id": "ORG-B", "status": "due", "cycle": "2026-09"},
        ])
        self.assertEqual(plan["jobs"], [])
        self.assertIn({"company": "pb-alpha", "reason": "scan_disabled"}, plan["held"])
        self.assertIn({"company": "pb-beta", "reason": "no_usable_sources"}, plan["held"])


if __name__ == "__main__":
    unittest.main()
