import json
import multiprocessing
import tempfile
import time
import unittest
from pathlib import Path

from talent_ingest.run_budget import (
    BudgetConflict, BudgetExceeded, BudgetLedger, BudgetValidationError,
    _state_checksum,
)


LIMITS = {"calls": 4, "pages": 8, "tokens": 1000, "currency": 500}
ONE_CALL = {"calls": 1, "pages": 2, "tokens": 100, "currency": 25}


def _reserve_worker(path, key, queue):
    try:
        result = BudgetLedger(path, "update", LIMITS).reserve(key, {
            "calls": 1, "pages": 0, "tokens": 0, "currency": 0,
        }, access="network")
        queue.put(("ok", result["reused"]))
    except Exception as exc:
        queue.put(("error", type(exc).__name__ + ": " + str(exc)))


def _hold_lock_until_killed(lock_path, queue):
    from talent_ingest.run_budget import _ExclusiveFileLock

    with _ExclusiveFileLock(lock_path):
        queue.put("locked")
        time.sleep(60)


class RunBudgetTests(unittest.TestCase):
    def test_reservation_is_durable_and_idempotent_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            first = BudgetLedger(path, "update", LIMITS).reserve(
                "provider:request:1", ONE_CALL, access="paid"
            )
            replay = BudgetLedger(path, "update", dict(reversed(list(LIMITS.items())))).reserve(
                "provider:request:1", dict(reversed(list(ONE_CALL.items()))), access="paid"
            )

            self.assertFalse(first["reused"])
            self.assertTrue(first["dispatch_authorized"])
            self.assertTrue(replay["reused"])
            self.assertFalse(replay["dispatch_authorized"])
            self.assertEqual(replay["spent"], ONE_CALL)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["reservations"]), 1)
            self.assertEqual(saved["kind"], "local_run_budget_checkpoint")
            self.assertFalse(saved["canonical"])

    def test_conflicting_key_and_exhaustion_do_not_mutate_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            ledger = BudgetLedger(path, "update", LIMITS)
            ledger.reserve("same", ONE_CALL, access="paid")
            with self.assertRaises(BudgetConflict):
                ledger.reserve("same", {**ONE_CALL, "tokens": 101}, access="paid")
            with self.assertRaises(BudgetConflict):
                ledger.reserve("same", ONE_CALL, access="network")
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("too-much", {**ONE_CALL, "calls": 4}, access="paid")
            self.assertEqual(ledger.snapshot()["spent"], ONE_CALL)
            self.assertEqual(len(ledger.snapshot()["reservations"]), 1)

    def test_uncertain_outcome_is_not_refunded_and_retry_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            BudgetLedger(path, "update", LIMITS).reserve("attempt-1", ONE_CALL, access="paid")
            # A process/provider crash happens here: there is deliberately no refund or completion call.
            replay = BudgetLedger(path, "update", LIMITS).reserve("attempt-1", ONE_CALL, access="paid")
            retry = BudgetLedger(path, "update", LIMITS).reserve("attempt-2", ONE_CALL, access="paid")
            self.assertTrue(replay["reused"])
            self.assertFalse(retry["reused"])
            self.assertEqual(retry["spent"], {k: v * 2 for k, v in ONE_CALL.items()})

    def test_modes_and_explicit_update_budget_are_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(BudgetValidationError, "explicit"):
                BudgetLedger(root / "missing.json", "update")
            for mode in ("offline-audit", "verify"):
                ledger = BudgetLedger(root / (mode + ".json"), mode)
                for access in ("network", "paid"):
                    with self.assertRaisesRegex(BudgetValidationError, mode):
                        ledger.reserve("request-" + access, {
                            "calls": 1, "pages": 0, "tokens": 0, "currency": 0,
                        }, access=access)
                with self.assertRaisesRegex(BudgetValidationError, "zero"):
                    BudgetLedger(root / (mode + "-nonzero.json"), mode, LIMITS)

    def test_costs_reject_negative_bool_missing_extra_unknown_and_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = BudgetLedger(Path(tmp) / "budget.json", "update", LIMITS)
            invalid = [
                {"calls": -1, "pages": 0, "tokens": 0, "currency": 0},
                {"calls": True, "pages": 0, "tokens": 0, "currency": 0},
                {"calls": 1, "pages": 0, "tokens": 0},
                {"calls": 1, "pages": 0, "tokens": 0, "currency": 0, "usd": 1},
                {"calls": None, "pages": 0, "tokens": 0, "currency": 0},
                {"calls": 0, "pages": 0, "tokens": 0, "currency": 0},
            ]
            for index, cost in enumerate(invalid):
                with self.subTest(cost=cost), self.assertRaises(BudgetValidationError):
                    ledger.reserve("invalid-" + str(index), cost, access="network")
            with self.assertRaises(BudgetValidationError):
                ledger.reserve("", ONE_CALL, access="paid")
            with self.assertRaises(BudgetValidationError):
                ledger.reserve("x", ONE_CALL, access="mystery")

    def test_integer_units_are_bounded_for_json_interoperability(self):
        with tempfile.TemporaryDirectory() as tmp:
            maximum = 2 ** 53 - 1
            limits = {name: maximum for name in LIMITS}
            ledger = BudgetLedger(Path(tmp) / "budget.json", "update", limits)
            result = ledger.reserve(
                "largest-safe",
                {"calls": maximum, "pages": 0, "tokens": 0, "currency": 0},
                access="network",
            )
            self.assertEqual(result["spent"]["calls"], maximum)
            with self.assertRaises(BudgetValidationError):
                BudgetLedger(
                    Path(tmp) / "too-large.json",
                    "update",
                    {**limits, "calls": maximum + 1},
                )

    def test_checkpoint_shapes_timestamps_and_checksum_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            BudgetLedger(path, "update", LIMITS).reserve("one", ONE_CALL, access="paid")
            original = json.loads(path.read_text(encoding="utf-8"))

            damaged = dict(original)
            damaged["spent"] = {**damaged["spent"], "calls": 2}
            path.write_text(json.dumps(damaged), encoding="utf-8")
            with self.assertRaisesRegex(BudgetValidationError, "checksum"):
                BudgetLedger(path, "update", LIMITS).snapshot()

            extra = dict(original)
            extra["unexpected"] = "field"
            extra["checkpoint_sha256"] = _state_checksum(extra)
            path.write_text(json.dumps(extra), encoding="utf-8")
            with self.assertRaisesRegex(BudgetValidationError, "shape"):
                BudgetLedger(path, "update", LIMITS).snapshot()

            naive = json.loads(json.dumps(original))
            naive["updated_at"] = "2026-09-21T10:00:00"
            naive["checkpoint_sha256"] = _state_checksum(naive)
            path.write_text(json.dumps(naive), encoding="utf-8")
            with self.assertRaisesRegex(BudgetValidationError, "timestamp"):
                BudgetLedger(path, "update", LIMITS).snapshot()

    def test_existing_checkpoint_mode_limits_and_corruption_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            BudgetLedger(path, "update", LIMITS).reserve("one", ONE_CALL, access="paid")
            with self.assertRaises(BudgetConflict):
                BudgetLedger(path, "update", {**LIMITS, "calls": 5}).snapshot()
            with self.assertRaises(BudgetConflict):
                BudgetLedger(path, "verify").snapshot()
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(BudgetValidationError, "checkpoint"):
                BudgetLedger(path, "update", LIMITS).snapshot()

    def test_process_death_releases_lock_and_does_not_create_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            ctx = multiprocessing.get_context("spawn")
            queue = ctx.Queue()
            process = ctx.Process(
                target=_hold_lock_until_killed, args=(str(path) + ".lock", queue)
            )
            process.start()
            self.assertEqual(queue.get(timeout=10), "locked")
            process.terminate()
            process.join(10)
            self.assertFalse(process.is_alive())

            result = BudgetLedger(path, "update", LIMITS).reserve(
                "after-crash", ONE_CALL, access="paid"
            )
            self.assertTrue(result["dispatch_authorized"])
            self.assertEqual(result["spent"], ONE_CALL)

    def test_cross_process_reservations_are_serialized_without_lost_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            ctx = multiprocessing.get_context("spawn")
            queue = ctx.Queue()
            processes = [
                ctx.Process(target=_reserve_worker, args=(str(path), "request-" + str(i), queue))
                for i in range(4)
            ]
            for process in processes:
                process.start()
            for process in processes:
                process.join(20)
                self.assertFalse(process.is_alive())
                self.assertEqual(process.exitcode, 0)
            results = [queue.get(timeout=5) for _ in processes]
            self.assertEqual(results, [("ok", False)] * 4)
            state = BudgetLedger(path, "update", LIMITS).snapshot()
            self.assertEqual(state["spent"]["calls"], 4)
            self.assertEqual(len(state["reservations"]), 4)


if __name__ == "__main__":
    unittest.main()
