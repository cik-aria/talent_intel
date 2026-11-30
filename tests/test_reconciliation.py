import copy
import tempfile
import unittest
from datetime import datetime, timezone

from talent_ingest.reconciliation import (
    ReconciliationError, apply_reconciliation_item, build_reconciliation_queue,
)
from talent_ingest.source_registry import fingerprint

NOW = datetime(2026, 9, 21, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self, aliases=None): self.aliases = aliases or []
    def records(self, table): return copy.deepcopy(self.aliases if table == "entity_aliases" else [])


class FakeResolver:
    def __init__(self, decisions, aliases=None):
        self.decisions = decisions; self.client = FakeClient(aliases); self.persisted = []
        self.policy = {"version": "test:v1", "honorifics": []}
    def resolve(self, observation, *, now): return copy.deepcopy(self.decisions[observation["name_raw"]])
    def persist(self, decision, *, now): self.persisted.append(copy.deepcopy(decision)); return {"id": "resolution00001"}


def observation(name="Dr. Jane Tan"):
    return {"entity_type": "person", "name_raw": name, "context_company": "company0000001",
            "role_title": "Chairperson", "registration_number": "", "jurisdiction": "",
            "profile_url": "", "evidence": [{"source": "source000000001", "quote": name,
            "quote_start": 0, "quote_end": len(name)}]}


def decision(name="Dr. Jane Tan", selected="person000000001", outcome="matched", contradictions=None):
    obs = observation(name)
    value = {"entity_type": "person", "observation": obs, "observation_key": fingerprint(obs),
             "outcome": outcome, "selected_id": selected, "candidates": [], "candidate_count": 1,
             "candidate_revisions": {"tables": {}}, "contradictions": contradictions or [],
             "evidence_bindings": [{"source": "source000000001", "hash": "a" * 64, "registry": "b" * 64}],
             "policy_version": "test:v1", "policy_fingerprint": "c" * 64, "method": "deterministic",
             "reason": "corroborated_unique_identity" if selected else "no_safe_unique_match"}
    value["input_fingerprint"] = fingerprint(value)
    return value


class ReconciliationTests(unittest.TestCase):
    def test_duplicate_observation_has_stable_checkpoint_and_retry_count(self):
        d = decision(); resolver = FakeResolver({"Dr. Jane Tan": d})
        first = build_reconciliation_queue(resolver, [observation(), observation()], now=NOW)
        second = build_reconciliation_queue(resolver, [observation()], now=NOW)
        self.assertEqual(1, len(first["items"]))
        self.assertEqual(2, first["items"][0]["occurrences"])
        self.assertEqual(first["items"][0]["id"], second["items"][0]["id"])
        self.assertEqual("ready_alias", first["items"][0]["status"])
        self.assertEqual("Dr. Jane Tan", first["items"][0]["raw_name"])
        self.assertEqual(observation()["evidence"], first["items"][0]["evidence"])

    def test_conflicting_and_name_only_decisions_are_held(self):
        a = decision("Same Alias", "person000000001")
        b = decision("SAME ALIAS", "person000000002")
        weak = decision("Name Only", "", "uncertain")
        established = decision("Established Duplicate", "", "uncertain", [{"reason": "conflicting_registration"}])
        established["candidate_count"] = 2
        resolver = FakeResolver({"Same Alias": a, "SAME ALIAS": b, "Name Only": weak, "Established Duplicate": established})
        queue = build_reconciliation_queue(resolver, [observation("Same Alias"), observation("SAME ALIAS"), observation("Name Only"), observation("Established Duplicate")], now=NOW)
        statuses = {item["raw_name"]: item["status"] for item in queue["items"]}
        self.assertEqual("conflict", statuses["Same Alias"])
        self.assertEqual("conflict", statuses["SAME ALIAS"])
        self.assertEqual("unresolved", statuses["Name Only"])
        self.assertEqual("conflict", statuses["Established Duplicate"])
        duplicate = next(item for item in queue["items"] if item["raw_name"] == "Established Duplicate")
        self.assertEqual([{"reason": "conflicting_registration"}], duplicate["decision"]["contradictions"])

    def test_apply_rejects_tamper_live_alias_conflict_and_stale_decision(self):
        d = decision(); resolver = FakeResolver({"Dr. Jane Tan": d})
        item = build_reconciliation_queue(resolver, [observation()], now=NOW)["items"][0]
        with self.assertRaisesRegex(ReconciliationError, "checkpoint"):
            apply_reconciliation_item(resolver, {**item, "raw_name": "Changed"}, now=NOW)
        forged = copy.deepcopy(item)
        forged["evidence"] = [{"source": "other", "quote": "fake", "quote_start": 0, "quote_end": 4}]
        forged["checkpoint_sha256"] = fingerprint({k: v for k, v in forged.items() if k != "checkpoint_sha256"})
        with self.assertRaisesRegex(ReconciliationError, "decision bindings"):
            apply_reconciliation_item(resolver, forged, now=NOW)
        resolver.client.aliases = [{"status": "accepted", "alias_type": "name", "namespace": "source_name",
            "alias_raw": "Dr. Jane Tan", "context_company": "company0000001", "person": "person000000002", "company": ""}]
        with self.assertRaisesRegex(ReconciliationError, "live alias conflict"):
            apply_reconciliation_item(resolver, item, now=NOW)
        resolver.client.aliases = []
        resolver.persist = lambda decision, now: (_ for _ in ()).throw(ValueError("stale or modified identity decision"))
        with self.assertRaisesRegex(ValueError, "stale"):
            apply_reconciliation_item(resolver, item, now=NOW)

    def test_disposable_pb_persists_only_existing_resolver_alias_and_preserves_masters(self):
        from tests.relational_fixture import Fixture
        from talent_ingest.artifacts import save_snapshot
        from talent_ingest.entity_resolution import EntityResolver
        from talent_ingest.relational_schema import migrate
        from talent_ingest.source_registry import SourceRegistry, path_for
        pb = Fixture(); self.addCleanup(pb.close)
        people, orgs = pb.seed([{"name": "full_name", "type": "text"}], [{"full_name": "Jane Tan"}])
        migrate(pb.client, dry_run=False); person, company = people[0], orgs[0]
        pb.client.request("POST", path_for("person_history"), {"person": person["id"], "company": company["id"],
            "role_title": "Chairperson", "appointment_status": "current", "verification_status": "verified"})
        registry = SourceRegistry(pb.client, pb.root / "sources")
        endpoint = registry.register_endpoint(company=company["id"], url="https://example.org/board", purpose="board",
            allowed_facts=["full_name"], adapter_version="reconcile-synthetic:v1")
        text = "Official board: Dr. Jane Tan, Chairperson"
        manifest = save_snapshot(registry.root, company=company["name"], org_id=company["org_id"], website="https://example.org",
            pages=[{"url": endpoint["url"], "fetched_at": NOW.isoformat(), "content": text}], failures=[])
        source = registry.import_capture(endpoint["id"], manifest, now=NOW)
        obs = observation(); obs["context_company"] = company["id"]; obs["evidence"] = [{"source": source["id"], "quote": text, "quote_start": 0, "quote_end": len(text)}]
        resolver = EntityResolver(registry, observers={"reconcile-synthetic:v1": lambda e, s, c, o: c == text and o == obs})
        before_orgs = pb.client.records("organisations")
        item = build_reconciliation_queue(resolver, [obs], now=NOW)["items"][0]
        pb.client.request("POST", path_for("people"), {"full_name": "Unrelated Person"})
        with self.assertRaisesRegex(ValueError, "stale"):
            apply_reconciliation_item(resolver, item, now=NOW)
        self.assertEqual([], pb.client.records("identity_resolutions"))
        item = build_reconciliation_queue(resolver, [obs], now=NOW)["items"][0]
        before_people = pb.client.records("people")
        first = apply_reconciliation_item(resolver, item, now=NOW)
        second = apply_reconciliation_item(resolver, item, now=NOW)
        self.assertEqual(first, second)
        self.assertEqual(before_people, pb.client.records("people")); self.assertEqual(before_orgs, pb.client.records("organisations"))
        alias = pb.client.records("entity_aliases")[0]
        self.assertEqual("Dr. Jane Tan", alias["alias_raw"])
        self.assertEqual(item["evidence"], obs["evidence"])
        self.assertEqual(1, len(pb.client.records("identity_resolutions")))


if __name__ == "__main__": unittest.main()
