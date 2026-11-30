"""Exercise schema expansion, backfill, cutover, writes, reports and rollback
against a disposable PocketBase 0.22.14 database.

Uses the production entity-apply hook for writes and a separate shadow hook
for migration. Synthetic records and certifiers test integration only.
No production credentials, scheduled services or live data are required."""
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from relational_fixture import Fixture
from talent_ingest.artifacts import save_snapshot
from talent_ingest.entity_apply import ROOT as ENTITY_ROOT
from talent_ingest.history_updates import plan_history
from talent_ingest.migration import build_manifest, backfill, load_historical_snapshot, save_bundle, verify_backfill
from talent_ingest.pocketbase import checksum
from talent_ingest.proposal_orchestration import dispatch_payload, stage_history_proposal
from talent_ingest.read_model import acquire_snapshot
from talent_ingest.relational_report import build_report
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import SourceRegistry, path_for

REHEARSAL_ROOT = ROOT / "var" / "relational_migration" / "cutover_rehearsal"


def synthetic_snapshot(n_people=20, n_orgs=5):
    """A small but realistic legacy pre-migration snapshot: people with a nested roles
    array in the exact shape talent_ingest.migration.history_row expects."""
    orgs = [{"id": f"org{i:012d}", "org_id": f"ORG{i:03d}", "name": f"Company {i}"} for i in range(1, n_orgs + 1)]
    people = []
    for i in range(1, n_people + 1):
        org = orgs[i % n_orgs]
        ended = i % 4 == 0
        role = {
            "organization": org["name"], "org_id": org["org_id"], "role_title": f"Director {i}",
            "year_from": 2015 + (i % 8), "month_from": (i % 12) + 1,
            "status": "ended" if ended else "current", "is_current": not ended,
        }
        if ended:
            role["year_to"] = 2024
            role["month_to"] = 1
        people.append({"id": f"per{i:012d}", "full_name": f"Rehearsal Person {i}", "slug": f"rehearsal-{i}",
                       "roles": [role], "is_manually_edited": False})
    result = {"schema_version": 1, "kind": "pb_snapshot", "authority": "pocketbase",
              "source_url": "http://127.0.0.1:0", "fetched_at": "2026-09-01T00:00:00Z",
              "collections": {"people": people, "organisations": orgs, "deletions": []}}
    result["sha256"] = checksum(result)
    return result


def inferred_fields(records, extra=()):
    system = {"id", "created", "updated", "collectionId", "collectionName", "expand"}
    names = set().union(*(r.keys() for r in records)) - system
    fields = []
    for name in sorted(names):
        types = {type(r[name]) for r in records if r.get(name) is not None}
        kind = ("bool" if types <= {bool} else "number" if types <= {int, float} else
                "text" if types <= {str} else "json")
        if name == "roles":
            kind = "json"
        field = {"name": name, "type": kind}
        if kind == "json":
            field["options"] = {"maxSize": 10_000_000}
        fields.append(field)
    for name in extra:
        if name not in names:
            fields.append({"name": name, "type": "bool"})
    return fields


def main():
    result = {"phase": None}
    snapshot = synthetic_snapshot()
    pb = Fixture(hooks=ENTITY_ROOT / "pb_hooks" / "talent_entity_apply.pb.js")
    try:
        # backfill() dispatches through the separate schema inventory-backfill shadow-migration route
        # (/api/talent/migration/shadow-person), registered by a second hook file that must
        # load alongside the real production v2 writer hook - PocketBase loads every .pb.js
        # file present at process start, so add it and restart once, before any other setup.
        import shutil
        shutil.copy2(ROOT / "scripts" / "pb_rehearsal_hooks" / "relational_shadow.pb.js",
                     pb.hooks / "relational_shadow.pb.js")
        pb.close()
        pb.start()

        client = pb.client
        result["phase"] = "expand:sandbox_marker"
        client.request("POST", "/api/collections", {
            "name": "talent_migration_sandbox", "type": "base",
            "schema": [{"name": "purpose", "type": "text"}],
            "listRule": None, "viewRule": None, "createRule": None, "updateRule": None, "deleteRule": None})
        client.request("POST", "/api/collections/talent_migration_sandbox/records", {"purpose": "relational-shadow-only"})

        result["phase"] = "expand:legacy_collections"
        for name, extra in (("organisations", ()), ("people", ("is_manually_edited",))):
            records = snapshot["collections"][name]
            client.request("POST", "/api/collections", {
                "name": name, "type": "base", "schema": inferred_fields(records, extra),
                "listRule": None, "viewRule": None, "createRule": None, "updateRule": None, "deleteRule": None})
            for record in records:
                client.request("POST", "/api/collections/" + name + "/records",
                               {k: v for k, v in record.items() if k != "sha256"})
        # Original field VALUES, keyed by id, taken before the additive migration. The schema
        # migration legitimately adds new default fields (revision, is_manually_edited, etc.),
        # which changes each record's overall shape/checksum - that is expected and not a
        # preservation failure. What must never change is the value of a field that already
        # existed pre-migration.
        before_by_id = {n: {r["id"]: dict(r) for r in client.records(n)} for n in ("people", "organisations")}

        result["phase"] = "expand:additive_schema_migration"
        migration_result = migrate(client, dry_run=False)
        result["schema_migration"] = migration_result
        for name in ("people", "organisations"):
            after_by_id = {r["id"]: r for r in client.records(name)}
            if set(after_by_id) != set(before_by_id[name]):
                raise AssertionError("additive schema migration must not add/remove " + name + " records")
            for record_id, original in before_by_id[name].items():
                current = after_by_id[record_id]
                changed = [key for key, value in original.items() if current.get(key) != value]
                if changed:
                    raise AssertionError(f"additive schema migration changed pre-existing {name} "
                                         f"field(s) {changed} on {record_id}")

        result["phase"] = "backfill:manifest_and_shadow_write"
        manifest = save_bundle(snapshot, REHEARSAL_ROOT / "bundle")
        first_run = backfill(client, manifest, snapshot)
        second_run = backfill(client, manifest, snapshot)  # idempotent replay
        verification = verify_backfill(client, manifest, snapshot)
        # Idempotent replay reports EVERYTHING as already_applied, not a repeat of applied - the
        # two dicts are never equal by design (mirrors var/relational_migration/full-corpus-
        # result.json's own first_run/second_run shape). The real check: zero new applies second
        # time, and every person that was applied the first time now shows already_applied.
        idempotent = (second_run["applied"] == 0 and second_run["already_applied"] == first_run["applied"])
        result["backfill"] = {"first_run": first_run, "second_run": second_run,
                              "second_run_is_idempotent": idempotent, "verification": verification}
        if not idempotent:
            raise AssertionError(f"backfill replay was not idempotent: first={first_run} second={second_run}")
        if verification.get("verified_people") != len(snapshot["collections"]["people"]):
            raise AssertionError("backfill verification did not cover every seeded person")

        result["phase"] = "switch:v2_write_state"
        client.request("POST", "/api/collections", {
            "name": "pipeline_services", "type": "auth",
            "schema": [{"name": "enabled", "type": "bool"}],
            "options": {"allowEmailAuth": True, "allowUsernameAuth": False, "minPasswordLength": 8},
            "listRule": None, "viewRule": None, "createRule": None, "updateRule": None, "deleteRule": None})
        actor = client.request("POST", path_for("pipeline_services"), {
            "email": "rehearsal-service@example.org", "password": "Rehearsal-Service-123",
            "passwordConfirm": "Rehearsal-Service-123", "enabled": True})
        auth = requests.post(pb.url + "/api/collections/pipeline_services/auth-with-password",
                             json={"identity": "rehearsal-service@example.org", "password": "Rehearsal-Service-123"}, timeout=10)
        auth.raise_for_status()
        headers = {"Authorization": "Bearer " + auth.json()["token"]}
        client.request("POST", path_for("entity_write_state"), {"id": "v2state00000001", "mode": "v2_rehearsal", "generation": 0})

        result["phase"] = "write:one_real_v2_correction"
        target_person = snapshot["collections"]["people"][0]
        # Find this person's actual backfilled history row via the relational projection.
        histories = [h for h in client.records("person_history") if h["person"] == target_person["id"]]
        if len(histories) != 1:
            raise AssertionError("expected exactly one backfilled history row for the rehearsal target")
        history = histories[0]
        target_company = client.request("GET", path_for("organisations", history["company"]))
        registry = SourceRegistry(client, pb.root / "captures")
        endpoint = registry.register_endpoint(
            company=history["company"], url="https://example.org/rehearsal-correction",
            purpose="board", allowed_facts=["role_title", "role_title_raw", "start_year", "start_month",
                                           "start_day", "start_precision"], adapter_version="synthetic-cutover:v1")
        now = datetime.now(timezone.utc) - timedelta(seconds=1)
        text = "Correction: role confirmed as Chairman effective the recorded start date."
        manifest_path = save_snapshot(registry.root, company=target_company["name"], org_id=target_company["org_id"],
                                      website="https://example.org", pages=[{"url": endpoint["url"], "content": text, "fetched_at": now.isoformat()}], failures=[])
        source = registry.import_capture(endpoint["id"], manifest_path, now=now)
        observation = {"event": "correction", "person": history["person"], "company": history["company"],
                       "role_title": "Chairman", "effective_date": f"{history['start_year']}-{history['start_month']:02d}-{history['start_day'] or 1:02d}" if history["start_day"] else
                                     (f"{history['start_year']}-{history['start_month']:02d}" if history["start_month"] else f"{history['start_year']}"),
                       "episode_id": history["id"], "expected_revision": history["revision"],
                       "evidence": [{"source": source["id"], "quote": text, "quote_start": 0, "quote_end": len(text)}]}
        proposal = plan_history(observation, [history], as_of=now.date())
        if proposal["outcome"] != "proposed":
            raise AssertionError("rehearsal correction proposal was held, not proposed: " + json.dumps(proposal))
        certifiers = {"synthetic-cutover:v1": lambda e, s, c, o, p=None: c == text}
        plan = stage_history_proposal(registry, proposal, actor=actor["id"], now=now, certifiers=certifiers)
        response = requests.post(pb.url + "/api/talent/v2/apply", headers=headers, json=dispatch_payload(plan), timeout=15)
        if response.status_code != 200 or response.json().get("outcome") != "applied":
            raise AssertionError("real v2 write failed during rehearsal: " + response.text)
        write_result = response.json()
        result["v2_write"] = {"status": "applied", "target_id": write_result["target_id"], "revision": write_result["revision"]}

        result["phase"] = "verify:legacy_compat_roles_stay_current_not_stale"
        person_after = client.request("GET", path_for("people", target_person["id"]))
        matching_role = next((r for r in person_after["roles"] if r["history_id"] == history["id"]), None)
        if matching_role is None or matching_role["role_title"] != "Chairman":
            raise AssertionError("legacy people.roles compatibility array did not reflect the v2 write - "
                                 "this would be exactly the stale-array condition the exit gate forbids")
        result["legacy_roles_after_write"] = {"role_title": matching_role["role_title"], "history_id": matching_role["history_id"]}

        result["phase"] = "verify:writer_lockout_blocks_legacy_rest"
        direct = requests.patch(pb.url + path_for("person_history", history["id"]), headers={"Authorization": "Bearer " + pb.token},
                                json={"role_title": "Forged"}, timeout=5)
        result["writer_lockout"] = {"direct_admin_rest_patch_status": direct.status_code,
                                    "blocked_as_expected": direct.status_code in (400, 403, 404)}
        if direct.status_code not in (400, 403, 404):
            raise AssertionError("legacy direct REST write to person_history was NOT blocked in v2_rehearsal mode")

        result["phase"] = "cache:s11_generation_from_backfilled_and_corrected_data"
        acquired = acquire_snapshot(client)
        report = build_report(acquired)
        person_row = next(p for p in report["people"] if p["_pid"] == target_person["id"])
        corrected_role = next((r for r in person_row["roles"] if r["history_id"] == history["id"]), None)
        if corrected_role is None or corrected_role["role_title"] != "Chairman":
            raise AssertionError("S11 report cache did not reflect the v2 correction")
        result["cache_generation"] = {"total_people": report["stats"]["total"],
                                      "baseline_fingerprint": report["_cache"]["baseline_fingerprint"],
                                      "corrected_person_role_title": corrected_role["role_title"]}
        untouched = [p for p in report["people"] if p["_pid"] != target_person["id"]]
        if len(untouched) != len(snapshot["collections"]["people"]) - 1:
            raise AssertionError("cache generation lost or duplicated an untouched person")

        result["phase"] = "rollback:freeze_both_writer_families"
        client.request("PATCH", path_for("entity_write_state", "v2state00000001"), {"mode": "frozen"})
        legacy = requests.patch(pb.url + path_for("people", target_person["id"]),
                                headers={"Authorization": "Bearer " + pb.token},
                                json={"full_name": "Direct legacy write while paused"}, timeout=5)
        v2 = requests.post(pb.url + "/api/talent/v2/apply", headers=headers,
                           json=dispatch_payload(plan), timeout=15)
        result["rollback_pause"] = {
            "mode": "frozen",
            "v2_route_now_rejects": v2.status_code != 200,
            "direct_rest_write_status_while_paused": legacy.status_code,
            "legacy_rest_blocked_while_paused": legacy.status_code in (400, 403),
        }
        if not result["rollback_pause"]["legacy_rest_blocked_while_paused"] or not result["rollback_pause"]["v2_route_now_rejects"]:
            raise AssertionError("frozen mode must block both writer families")
        if client.request("GET", path_for("people", target_person["id"]))["full_name"] != "Rehearsal Person 1":
            raise AssertionError("freeze probe changed the canonical person")

        result["phase"] = "complete"
        result["canonical_masters_final_check"] = {
            "people_count": len(client.records("people")), "organisations_count": len(client.records("organisations")),
            "person_history_count": len(client.records("person_history")),
        }
    finally:
        pb.close()

    REHEARSAL_ROOT.mkdir(parents=True, exist_ok=True)
    (REHEARSAL_ROOT / "result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps(result, indent=2, default=str))
    return result


if __name__ == "__main__":
    main()
