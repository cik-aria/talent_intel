import copy
import unittest

from talent_ingest.risk_scan_outcomes import report_scan_outcome

PERSON = {"person": "person000000001"}
OTHER = {"person": "person000000002"}
REF = {"source": "source000000001", "quote": "Certified source checked", "quote_start": 4, "quote_end": 28}


def certify_complete(value, expected_subject):
    return (value["subject"] == expected_subject == PERSON
            and value["evidence"] == [REF]
            and value["detail"] == "bounded certified sources completed")


def scan(**changes):
    value = {
        "scan_key": "a" * 32,
        "retry_of": "",
        "subject": PERSON,
        "status": "completed",
        "certified": True,
        "findings": [],
        "evidence": [REF],
        "detail": "bounded certified sources completed",
    }
    value.update(changes)
    return value


class RiskScanOutcomeTests(unittest.TestCase):
    def test_completed_certified_no_findings_is_diagnostic_only(self):
        source = scan()
        before = copy.deepcopy(source)
        result = report_scan_outcome(source, expected_subject=PERSON, existing=[], certify=certify_complete)
        self.assertEqual(result["classification"], "certified_no_findings")
        self.assertEqual(result["canonical_risk_records_created"], 0)
        self.assertEqual(result["evidence"], [REF])
        self.assertEqual(source, before)

    def test_wrong_subject_and_invalid_or_missing_source_are_rejected(self):
        cases = [
            scan(subject=OTHER),
            scan(evidence=[]),
            scan(evidence=[{**REF, "source": "bad"}]),
            scan(evidence=[{**REF, "quote_end": 999}]),
        ]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                report_scan_outcome(value, expected_subject=PERSON, existing=[], certify=certify_complete)

    def test_failed_partial_and_unsupported_never_become_no_findings(self):
        cases = [
            (scan(status="failed", certified=False, evidence=[], detail="transport failed"), "failed"),
            (scan(status="partial", certified=False, findings=["unverified candidate"], detail="one source failed"), "partial"),
            (scan(status="unsupported", certified=False, evidence=[], detail="adapter unavailable"), "unsupported"),
        ]
        for value, expected in cases:
            with self.subTest(status=expected):
                result = report_scan_outcome(value, expected_subject=PERSON, existing=[], certify=certify_complete)
                self.assertEqual(result["classification"], expected)
                self.assertEqual(result["canonical_risk_records_created"], 0)

    def test_completed_requires_trusted_scope_certifier(self):
        with self.assertRaisesRegex(ValueError, "trusted scan certification"):
            report_scan_outcome(scan(), expected_subject=PERSON, existing=[])
        for certifier in (
            lambda value, expected_subject: False,
            lambda value, expected_subject: expected_subject == OTHER,
        ):
            with self.subTest(certifier=certifier), self.assertRaisesRegex(ValueError, "trusted scan certification"):
                report_scan_outcome(scan(), expected_subject=PERSON, existing=[], certify=certifier)

    def test_completed_findings_are_routed_to_separate_evidenced_planner(self):
        result = report_scan_outcome(
            scan(findings=["candidate allegation"]), expected_subject=PERSON, existing=[], certify=certify_complete
        )
        self.assertEqual(result["classification"], "findings_require_risk_planner")
        self.assertEqual(result["canonical_risk_records_created"], 0)

    def test_replay_is_stable_and_retry_lineage_is_bounded(self):
        failed = report_scan_outcome(
            scan(status="failed", certified=False, evidence=[], detail="timeout"),
            expected_subject=PERSON,
            existing=[],
            certify=certify_complete,
        )
        replay = report_scan_outcome(
            scan(status="failed", certified=False, evidence=[], detail="timeout"),
            expected_subject=PERSON,
            existing=[failed],
            certify=certify_complete,
        )
        self.assertEqual(replay, failed)
        with self.assertRaises(ValueError):
            report_scan_outcome(
                scan(status="failed", certified=False, evidence=[], detail="different"),
                expected_subject=PERSON,
                existing=[failed],
                certify=certify_complete,
            )
        retry = scan(scan_key="b" * 32, retry_of=failed["id"])
        completed = report_scan_outcome(retry, expected_subject=PERSON, existing=[failed], certify=certify_complete)
        self.assertEqual(completed["retry_of"], failed["id"])
        self.assertNotEqual(completed["id"], failed["id"])
        with self.assertRaises(ValueError):
            report_scan_outcome(
                scan(scan_key="c" * 32, retry_of=completed["id"]),
                expected_subject=PERSON,
                existing=[failed, completed],
                certify=certify_complete,
            )


if __name__ == "__main__":
    unittest.main()
