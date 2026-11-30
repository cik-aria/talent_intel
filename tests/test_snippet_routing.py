"""Test snippet reuse and cache invalidation with a synthetic model callable."""
import json
import tempfile
import unittest
from pathlib import Path

from talent_ingest import snippet_routing as sr
from talent_ingest import update_run as ur
from talent_ingest.run_budget import BudgetLedger
from talent_ingest.update_run import ModeError

LIMITS = {"calls": 10, "pages": 50, "tokens": 100_000, "currency": 10_000}
ONE = {"calls": 1, "pages": 0, "tokens": 100, "currency": 10}
BASELINE = {"tables": {"people": {"count": 2, "fingerprint": "a" * 64}}}


def parser(content):
    return [{"key": row["id"], "content": row} for row in json.loads(content)]


def content(*rows):
    return json.dumps([{"id": key, "title": title} for key, title in rows])


class SnippetRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []

    def model(self, snippet):
        self.calls.append(snippet["id"])
        return {"person": snippet["title"].upper()}

    def budget(self, name="budget.json", mode="update"):
        return BudgetLedger(self.root / name, mode, LIMITS if mode == "update" else None)

    def plan(self, text, **scope):
        scope = {"parser_version": "p:v1", "policy_version": "pol:v1",
                 "candidate_revisions": BASELINE, **scope}
        return sr.route_snippets(self.root, sr.parse_snippets(parser, text), **scope)

    def execute(self, plan, mode="update", **kw):
        return sr.execute_routing(self.root, plan, mode=mode, budget=kw.pop("budget", self.budget()),
                                  model=kw.pop("model", self.model), cost=ONE, **kw)

    def test_parser_runs_first_and_only_changed_snippets_reach_the_model(self):
        first = self.execute(self.plan(content(("a", "Ann"), ("b", "Bob"))))
        self.assertEqual(["a", "b"], self.calls)
        self.assertEqual(2, first["dispatched"])
        second = self.execute(self.plan(content(("a", "Ann"), ("b", "Bob"), ("c", "Cy"))), budget=self.budget("b2.json"))
        self.assertEqual(["a", "b", "c"], self.calls, "only the new snippet is dispatched")
        self.assertEqual((2, 1), (second["reused"], second["dispatched"]))
        self.assertEqual({"a": {"person": "ANN"}, "b": {"person": "BOB"}, "c": {"person": "CY"}}, second["results"])

    def test_fully_cached_plan_needs_no_budget_and_is_allowed_in_verify_mode(self):
        self.execute(self.plan(content(("a", "Ann"))))
        plan = self.plan(content(("a", "Ann")))
        self.assertEqual([], plan["changed"])
        result = sr.execute_routing(self.root, plan, mode="verify")
        self.assertEqual({"a": {"person": "ANN"}}, result["results"])
        self.assertEqual(["a"], self.calls, "no second model call")

    def test_changed_snippets_fail_closed_outside_update_mode(self):
        plan = self.plan(content(("a", "Ann")))
        for mode in ("offline-audit", "verify"):
            with self.assertRaises(ModeError):
                sr.execute_routing(self.root, plan, mode=mode, budget=None, model=self.model, cost=ONE)
        self.assertEqual([], self.calls)

    def test_changed_content_is_redispatched_but_unchanged_content_is_not(self):
        self.execute(self.plan(content(("a", "Ann"), ("b", "Bob"))))
        self.execute(self.plan(content(("a", "Ann"), ("b", "Bobby"))), budget=self.budget("b2.json"))
        self.assertEqual(["a", "b", "b"], self.calls)

    def test_new_parser_policy_or_candidate_baseline_invalidates_the_cache(self):
        self.execute(self.plan(content(("a", "Ann"))))
        for change in ({"parser_version": "p:v2"}, {"policy_version": "pol:v2"},
                       {"candidate_revisions": {"tables": {"people": {"count": 3, "fingerprint": "b" * 64}}}}):
            plan = self.plan(content(("a", "Ann")), **change)
            self.assertEqual(1, len(plan["changed"]), change)
        self.assertEqual([], self.plan(content(("a", "Ann")))["changed"], "original scope still cached")

    def test_reused_reservation_after_crash_is_uncertain_not_redispatched_and_retry_needs_new_attempt(self):
        plan = self.plan(content(("a", "Ann")))
        budget = self.budget()
        # Simulate a crash between reservation and cache write: reserve under the exact key
        # execute_routing would use, but write nothing to the cache.
        key = sr.fingerprint([sr.ROUTING_VERSION, plan["scope"], plan["changed"][0]["sha256"], 1])
        budget.reserve(key, ONE, access="paid")
        result = self.execute(plan, budget=budget)
        self.assertEqual(["a"], result["uncertain"])
        self.assertEqual([], self.calls, "a receipt is never permission to dispatch")
        self.assertEqual(ONE, budget.snapshot()["spent"], "uncertain spend is retained, not refunded")
        retry = self.execute(plan, budget=budget, attempt=2)
        self.assertEqual(["a"], self.calls)
        self.assertEqual({"a": {"person": "ANN"}}, retry["results"])
        self.assertEqual({k: v * 2 for k, v in ONE.items()}, budget.snapshot()["spent"])

    def test_budget_exhaustion_stops_dispatch_and_keeps_already_cached_results(self):
        budget = BudgetLedger(self.root / "tight.json", "update", {**LIMITS, "calls": 1})
        result = self.execute(self.plan(content(("a", "Ann"), ("b", "Bob"))), budget=budget)
        self.assertEqual(["a"], self.calls)
        self.assertEqual(["b"], result["budget_exhausted"])
        self.assertEqual({"a": {"person": "ANN"}}, result["results"])
        self.assertEqual([], self.plan(content(("a", "Ann")))["changed"], "dispatched result stays cached")
        self.assertEqual(1, len(self.plan(content(("b", "Bob")))["changed"]), "undispatched snippet is not cached")

    def test_model_failure_or_bad_result_is_not_cached_and_spend_is_retained(self):
        def flaky(snippet):
            if snippet["id"] == "boom":
                raise RuntimeError("provider timeout")
            if snippet["id"] == "bad":
                return "not a dict"
            return {"ok": True}
        budget = self.budget()
        result = self.execute(self.plan(content(("boom", "x"), ("bad", "y"), ("ok", "z"))), budget=budget, model=flaky)
        self.assertEqual({"boom", "bad"}, {f["key"] for f in result["failed"]})
        self.assertEqual({"ok": {"ok": True}}, result["results"])
        self.assertEqual({k: v * 3 for k, v in ONE.items()}, budget.snapshot()["spent"])
        self.assertEqual(2, len(self.plan(content(("boom", "x"), ("bad", "y")))["changed"]))

    def test_malformed_parser_output_fails_closed(self):
        for bad in ("nope", [{"key": "a"}], [{"key": "", "content": 1}],
                    [{"key": "a", "content": 1}, {"key": "a", "content": 2}],
                    [{"key": "a", "content": float("nan")}]):
            with self.assertRaises(sr.SnippetRoutingError):
                sr.parse_snippets(lambda _: bad, "")

    def test_integrates_as_an_update_run_extract_stage(self):
        jobs_root = self.root / "jobs"
        plan_rows = [{"id": "u" * 15, "company": "orga00000000001", "org_id": "ORG1", "groups": ["P1"], "endpoints": []}]
        run = ur.get_or_create_run(jobs_root, {"cycle": "2026-09", "plan_id": "x", "jobs": plan_rows}, mode="update")
        text = content(("a", "Ann"))

        def extract(job):
            return sr.execute_routing(self.root, self.plan(text), mode="update",
                                      budget=self.budget(), model=self.model, cost=ONE)["results"]

        for stage in ("discovery", "capture"):
            ur.run_stage(jobs_root, run, "orga00000000001", stage, lambda job: {}, mode="update")
        job = ur.run_stage(jobs_root, run, "orga00000000001", "extract", extract, mode="update")
        self.assertEqual({"a": {"person": "ANN"}}, job["results"]["extract"])
        self.assertEqual(["a"], self.calls)

    def test_real_cimb_parser_snippets_are_keyed_by_profile_url(self):
        from talent_ingest.cimb import select_rows
        feed = [{"value": s, "list": [{"value": g, "directors": [
            {"title": n, "label": r, "path": f"https://www.cimb.com/en/who-we-are/leadership/{s}/{g}/{slug}.html"}]}]}
            for s, g, n, r, slug in [("board-of-directors", "cimb-group", "Jane Tan", "Director", "jane"),
                                      ("senior-management-team", "senior-management-team", "John Lim", "CEO", "john")]]
        snippets = sr.parse_snippets(lambda c: [{"key": r["profile_url"], "content": r} for r in select_rows(json.loads(c))],
                                     json.dumps(feed))
        self.assertEqual(2, len(snippets))
        plan = sr.route_snippets(self.root, snippets, parser_version="cimb:v1", policy_version="pol:v1",
                                 candidate_revisions=BASELINE)
        self.assertEqual(2, len(plan["changed"]))


if __name__ == "__main__":
    unittest.main()
