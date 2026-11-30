import copy
import unittest

from talent_ingest.monthly_receipts import (
    ReceiptContractUnavailable,
    ReceiptInputError,
    project_prior_successes,
)


class MonthlyReceiptTests(unittest.TestCase):
    def test_empty_available_collections_do_not_certify_no_prior_success(self):
        with self.assertRaisesRegex(ReceiptContractUnavailable, "committed monthly scan receipt"):
            project_prior_successes([], [], [])

    def test_organisation_and_source_timestamps_are_not_scan_receipts(self):
        organisations = [{"id": "pb-alpha", "org_id": "ORG-A", "last_success_at": "2026-09-20T00:00:00Z"}]
        sources = [{"id": "src-alpha", "company": "pb-alpha", "last_success_at": "2026-09-20T00:00:00Z"}]
        before = copy.deepcopy((organisations, sources))
        with self.assertRaises(ReceiptContractUnavailable):
            project_prior_successes(organisations, [], sources)
        self.assertEqual((organisations, sources), before)

    def test_entity_apply_audit_cannot_prove_full_company_scan(self):
        audits = [{
            "id": "audit-alpha", "operation_key": "operation-key",
            "result_json": '{"outcome":"applied","target_id":"pb-alpha"}',
            "created": "2026-09-20T00:00:00Z",
        }]
        with self.assertRaises(ReceiptContractUnavailable):
            project_prior_successes([{"id": "pb-alpha", "org_id": "ORG-A"}], audits, [])

    def test_malformed_supplied_collection_is_rejected_before_contract_gap(self):
        for bad in (None, {}, ["row"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ReceiptInputError):
                    project_prior_successes(bad, [], [])


if __name__ == "__main__":
    unittest.main()
