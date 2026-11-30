import copy
import unittest
from datetime import datetime, timezone

from talent_ingest.update_plan import PlanValidationError, plan_update


CONFIG = "a" * 64
AS_OF = datetime(2026, 9, 21, 0, 0, tzinfo=timezone.utc)

ORG_A = {
    "id": "orga00000000001",
    "org_id": "ORG00001",
    "name": "Alpha",
    "scan_enabled": True,
}
ORG_B = {
    "id": "orgb00000000001",
    "org_id": "ORG00002",
    "name": "Beta",
    "scan_enabled": True,
}
GROUPS = [
    {"id": "grp000000000001", "group_key": "glc", "selected": True},
    {"id": "grp000000000002", "group_key": "state_glc", "selected": True},
    {"id": "grp000000000003", "group_key": "agency", "selected": False},
]
MEMBERSHIPS = [
    {
        "id": "mem000000000001",
        "company": ORG_A["id"],
        "group_key": "glc",
        "status": "verified",
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": "",
    },
    {
        "id": "mem000000000002",
        "company": ORG_A["id"],
        "group_key": "state_glc",
        "status": "provisional",
        "effective_from": "",
        "effective_to": "",
    },
    {
        "id": "mem000000000003",
        "company": ORG_B["id"],
        "group_key": "glc",
        "status": "disputed",
        "effective_from": "",
        "effective_to": "",
    },
]
SOURCES = [
    {
        "id": "src000000000001",
        "company": ORG_A["id"],
        "url": "https://example.org/board",
        "purpose": "board",
        "adapter_version": "alpha-board:v1",
        "usability": "usable",
    },
    {
        "id": "src000000000002",
        "company": ORG_A["id"],
        "url": "https://example.org/management",
        "purpose": "management",
        "adapter_version": "alpha-management:v1",
        "usability": "usable",
    },
    {
        "id": "src000000000003",
        "company": ORG_B["id"],
        "url": "https://example.org/board",
        "purpose": "board",
        "adapter_version": "beta-board:v1",
        "usability": "usable",
    },
]


def make_plan(**overrides):
    values = {
        "organisations": copy.deepcopy([ORG_A, ORG_B]),
        "coverage_memberships": copy.deepcopy(MEMBERSHIPS),
        "coverage_groups": copy.deepcopy(GROUPS),
        "source_registry": copy.deepcopy(SOURCES),
        "cycle": "2026-09",
        "as_of": AS_OF,
        "config_sha256": CONFIG,
    }
    values.update(overrides)
    return plan_update(**values)


class UpdatePlanTests(unittest.TestCase):
    def test_overlapping_memberships_make_one_job_per_company(self):
        plan = make_plan()
        self.assertEqual([job["company"] for job in plan["jobs"]], [
            ORG_A["id"], ORG_B["id"],
        ])
        self.assertEqual(plan["jobs"][0]["groups"], ["glc", "state_glc"])
        self.assertEqual(plan["jobs"][1]["groups"], ["glc"])
        self.assertEqual(len(plan["jobs"]), 2)
        self.assertEqual(plan["mode"], "proposal")
        self.assertFalse(plan["network_performed"])
        self.assertFalse(plan["canonical_writes"])

    def test_reordered_inputs_produce_identical_plan_and_hashes(self):
        forward = make_plan(batch_ids=[ORG_A["id"], ORG_B["id"]])
        reverse = make_plan(
            organisations=list(reversed([ORG_A, ORG_B])),
            coverage_memberships=list(reversed(MEMBERSHIPS)),
            coverage_groups=list(reversed(GROUPS)),
            source_registry=list(reversed(SOURCES)),
            batch_ids=list(reversed([ORG_A["id"], ORG_B["id"]])),
        )
        selected = make_plan(batch_ids=[ORG_A["id"], ORG_B["id"]])
        self.assertEqual(reverse, selected)
        self.assertEqual(forward["plan_id"], reverse["plan_id"])
        self.assertEqual(forward["baseline_sha256"], reverse["baseline_sha256"])

    def test_batch_only_narrows_and_unknown_id_is_invalid(self):
        narrowed = make_plan(batch_ids=[ORG_B["id"]])
        self.assertEqual([job["company"] for job in narrowed["jobs"]], [ORG_B["id"]])
        with self.assertRaisesRegex(PlanValidationError, "unknown batch"):
            make_plan(batch_ids=[ORG_A["id"], "missing00000000"])
        with self.assertRaises(PlanValidationError):
            make_plan(batch_ids=[ORG_A["id"], ORG_A["id"]])

    def test_exact_url_fetch_is_shared_but_company_contexts_and_jobs_are_not(self):
        plan = make_plan()
        shared = [
            fetch for fetch in plan["fetches"]
            if fetch["url"] == "https://example.org/board"
        ]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["contexts"], [
            {"company": ORG_A["id"], "endpoint": "src000000000001"},
            {"company": ORG_B["id"], "endpoint": "src000000000003"},
        ])
        jobs = {job["company"]: job for job in plan["jobs"]}
        self.assertEqual(len(jobs), 2)
        self.assertEqual(
            jobs[ORG_A["id"]]["endpoints"][0]["fetch_id"],
            jobs[ORG_B["id"]]["endpoints"][0]["fetch_id"],
        )
        self.assertNotEqual(jobs[ORG_A["id"]]["id"], jobs[ORG_B["id"]]["id"])

    def test_native_company_without_external_org_id_can_plan(self):
        native = {
            "id": "orgc00000000001",
            "name": "Native PB Company",
            "scan_enabled": True,
        }
        membership = {
            **MEMBERSHIPS[0], "id": "mem000000000020", "company": native["id"],
        }
        source = {
            **SOURCES[0], "id": "src000000000020", "company": native["id"],
        }
        plan = make_plan(
            organisations=[native],
            coverage_memberships=[membership],
            source_registry=[source],
        )
        self.assertEqual(len(plan["jobs"]), 1)
        self.assertEqual(plan["jobs"][0]["company"], native["id"])
        self.assertEqual(plan["jobs"][0]["org_id"], "")

    def test_in_scope_company_without_usable_source_is_held(self):
        plan = make_plan(
            organisations=[ORG_A],
            coverage_memberships=[MEMBERSHIPS[0]],
            source_registry=[{**SOURCES[0], "usability": "needs_repair"}],
        )
        self.assertEqual(plan["jobs"], [])
        self.assertEqual(plan["holds"], [{
            "reason": "no_usable_sources",
            "key": ORG_A["id"],
            "company": ORG_A["id"],
        }])

    def test_ineligible_rows_are_excluded_and_data_gaps_are_held(self):
        disabled = {**ORG_B, "scan_enabled": False}
        unknown_membership = {
            **MEMBERSHIPS[0], "id": "mem000000000010", "company": "ghost0000000001"
        }
        unknown_source = {
            **SOURCES[0], "id": "src000000000010", "company": "ghost0000000001"
        }
        inactive = {
            **MEMBERSHIPS[0], "id": "mem000000000011",
            "company": ORG_B["id"], "effective_to": "2026-01-01T00:00:00Z",
        }
        unusable = {
            **SOURCES[1], "id": "src000000000011",
            "company": ORG_A["id"], "usability": "needs_repair",
        }
        plan = make_plan(
            organisations=[ORG_A, disabled],
            coverage_memberships=[MEMBERSHIPS[0], inactive, unknown_membership],
            source_registry=[SOURCES[0], unusable, unknown_source],
        )
        self.assertEqual([job["company"] for job in plan["jobs"]], [ORG_A["id"]])
        self.assertEqual({hold["reason"] for hold in plan["holds"]}, {
            "membership_unknown_company", "source_unknown_company",
        })

    def test_conflicting_duplicates_and_missing_scan_flag_hold_affected_company(self):
        conflict_org = {**ORG_A, "name": "Changed"}
        missing_flag = {key: value for key, value in ORG_B.items() if key != "scan_enabled"}
        plan = make_plan(
            organisations=[ORG_A, conflict_org, missing_flag],
            coverage_memberships=MEMBERSHIPS,
            source_registry=SOURCES,
        )
        self.assertEqual(plan["jobs"], [])
        reasons = {hold["reason"] for hold in plan["holds"]}
        self.assertIn("conflicting_organisation_id", reasons)
        self.assertIn("invalid_scan_enabled", reasons)

    def test_duplicate_membership_key_or_endpoint_id_holds_company(self):
        duplicate_membership = {
            **MEMBERSHIPS[0], "id": "mem000000000099", "status": "disputed"
        }
        duplicate_endpoint = {**SOURCES[2], "url": "https://example.org/other"}
        plan = make_plan(
            coverage_memberships=MEMBERSHIPS + [duplicate_membership],
            source_registry=SOURCES + [duplicate_endpoint],
        )
        self.assertEqual(plan["jobs"], [])
        reasons = {hold["reason"] for hold in plan["holds"]}
        self.assertIn("conflicting_membership_key", reasons)
        self.assertIn("conflicting_source_id", reasons)

    def test_conflicting_group_id_holds_members_of_both_group_variants(self):
        conflicting = {
            **GROUPS[2], "id": GROUPS[0]["id"], "selected": True,
        }
        plan = make_plan(coverage_groups=GROUPS + [conflicting])
        self.assertEqual(
            [job["company"] for job in plan["jobs"]], [ORG_A["id"]]
        )
        self.assertEqual(plan["jobs"][0]["groups"], ["state_glc"])
        reasons = {hold["reason"] for hold in plan["holds"]}
        self.assertIn("conflicting_group_id", reasons)
        self.assertIn("membership_conflicting_group", reasons)

    def test_job_and_fetch_ids_do_not_change_for_irrelevant_baseline_change(self):
        original = make_plan()
        extra = {
            "id": "src000000000099",
            "company": ORG_A["id"],
            "url": "https://example.org/old",
            "purpose": "board",
            "adapter_version": "old-board:v1",
            "usability": "unsuitable",
        }
        changed = make_plan(source_registry=SOURCES + [extra])
        self.assertNotEqual(original["baseline_sha256"], changed["baseline_sha256"])
        self.assertEqual(
            [job["id"] for job in original["jobs"]],
            [job["id"] for job in changed["jobs"]],
        )
        self.assertEqual(
            [fetch["id"] for fetch in original["fetches"]],
            [fetch["id"] for fetch in changed["fetches"]],
        )
        self.assertNotEqual(original["plan_id"], changed["plan_id"])

    def test_unselected_membership_still_requires_valid_effective_period(self):
        malformed = {
            "id": "mem000000000099",
            "company": ORG_A["id"],
            "group_key": "agency",
            "status": "verified",
            "effective_from": "not-a-time",
            "effective_to": "",
        }
        with self.assertRaisesRegex(PlanValidationError, "effective_from"):
            make_plan(coverage_memberships=MEMBERSHIPS + [malformed])

    def test_malformed_controls_and_unknown_enums_fail_closed(self):
        bad_calls = [
            {"cycle": "2026-9"},
            {"cycle": "2026-13"},
            {"cycle": "0000-01"},
            {"config_sha256": "ABC"},
            {"as_of": datetime(2026, 9, 21)},
            {"coverage_groups": [{**GROUPS[0], "selected": 1}]},
            {"source_registry": [{**SOURCES[0], "usability": "mystery"}]},
            {"source_registry": [{
                **SOURCES[0], "url": "https://example.org/bad path",
            }]},
            {"coverage_memberships": [{**MEMBERSHIPS[0], "status": "active"}]},
            {"coverage_memberships": [{
                **MEMBERSHIPS[0],
                "effective_from": "2026-02-01T00:00:00Z",
                "effective_to": "2026-01-01T00:00:00Z",
            }]},
        ]
        for patch in bad_calls:
            with self.subTest(patch=patch), self.assertRaises(PlanValidationError):
                make_plan(**patch)


if __name__ == "__main__":
    unittest.main()
