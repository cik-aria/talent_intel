"""Test update-runner CLI modes and disposable PocketBase acquisition.

Provider calls are not used. Update mode requires an explicit stage module."""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

from relational_fixture import Fixture
from talent_ingest.relational_schema import migrate
from talent_ingest.source_registry import path_for

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "update_talent.py"
CONFIG_SHA = "a" * 64


def run_cli(*args, env=None):
    import os
    environment = dict(os.environ)
    environment.setdefault("PYTHONPATH", str(ROOT / "tests"))
    if env:
        environment.update(env)
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                          text=True, cwd=str(ROOT), env=environment, timeout=180)


class CliArgumentGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_offline_audit_without_a_run_reports_nothing_and_opens_no_connection(self):
        result = run_cli("--mode", "offline-audit", "--cycle", "2026-09", "--jobs-root", self.tmp.name)
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIsNone(payload["run"])

    def test_offline_audit_refuses_connection_or_dispatch_arguments(self):
        for extra in (["--pb-url", "http://127.0.0.1:1"], ["--stage-module", "whatever"]):
            result = run_cli("--mode", "offline-audit", "--cycle", "2026-09",
                             "--jobs-root", self.tmp.name, *extra)
            self.assertEqual(1, result.returncode)
            self.assertIn("offline-audit", result.stderr)

    def test_update_mode_refuses_to_dispatch_without_operator_stage_callables(self):
        result = run_cli("--mode", "update", "--cycle", "2026-09", "--jobs-root", self.tmp.name,
                         "--pb-url", "http://127.0.0.1:1", "--config-sha256", CONFIG_SHA,
                         env={"TALENT_PB_TOKEN": "unused"})
        self.assertEqual(1, result.returncode)
        self.assertIn("--stage-module", result.stderr)
        self.assertIn("will not dispatch", result.stderr)

    def test_verify_mode_refuses_a_stage_module(self):
        result = run_cli("--mode", "verify", "--cycle", "2026-09", "--jobs-root", self.tmp.name,
                         "--pb-url", "http://127.0.0.1:1", "--config-sha256", CONFIG_SHA,
                         "--stage-module", "whatever", env={"TALENT_PB_TOKEN": "unused"})
        self.assertEqual(1, result.returncode)
        self.assertIn("forbids", result.stderr)

    def test_token_must_come_from_the_environment_not_the_command_line(self):
        result = run_cli("--mode", "verify", "--cycle", "2026-09", "--jobs-root", self.tmp.name,
                         "--pb-url", "http://127.0.0.1:1", "--config-sha256", CONFIG_SHA,
                         env={"TALENT_PB_TOKEN": ""})
        self.assertEqual(1, result.returncode)
        self.assertIn("TALENT_PB_TOKEN", result.stderr)

    def test_a_non_loopback_pocketbase_origin_is_refused(self):
        result = run_cli("--mode", "verify", "--cycle", "2026-09", "--jobs-root", self.tmp.name,
                         "--pb-url", "https://pocketbase.example.com", "--config-sha256", CONFIG_SHA,
                         env={"TALENT_PB_TOKEN": "unused"})
        self.assertEqual(1, result.returncode)
        self.assertIn("loopback", result.stderr)


class CliPopulationAcquisitionTests(unittest.TestCase):
    """Real disposable PocketBase: the population comes from PB, batch only narrows it."""

    def setUp(self):
        self.pb = Fixture()
        self.addCleanup(self.pb.close)
        _people, orgs = self.pb.seed([{"name": "full_name", "type": "text"}], [])
        migrate(self.pb.client, dry_run=False)
        self.company = orgs[0]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pb.client.request("PATCH", path_for("organisations", self.company["id"]),
                               {"scan_enabled": True})
        self.pb.client.request("POST", path_for("coverage_groups"),
                               {"group_key": "P1", "selected": True})
        self.pb.client.request("POST", path_for("coverage_memberships"),
                               {"company": self.company["id"], "group_key": "P1",
                                "status": "verified", "effective_from": "2026-01-01"})
        self.pb.client.request("POST", path_for("source_registry"),
                               {"company": self.company["id"],
                                "url": "https://example.org/board", "purpose": "leadership_roster",
                                "adapter_version": "synthetic-cli:v1", "usability": "usable",
                                "authority_class": "primary", "allowed_facts": ["role_title"]})

    def cli(self, *args, **kwargs):
        return run_cli(*args, "--jobs-root", self.tmp.name, "--pb-url", self.pb.url,
                       "--config-sha256", CONFIG_SHA, env={"TALENT_PB_TOKEN": self.pb.token}, **kwargs)

    def test_verify_acquires_population_plans_and_writes_no_canonical_record(self):
        before = {name: self.pb.client.records(name)
                  for name in ("organisations", "people", "person_history", "coverage_memberships")}
        result = self.cli("--mode", "verify", "--cycle", "2026-09")
        self.assertIn(result.returncode, (0, 4), result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual("verify", payload["mode"])
        self.assertEqual("update-run-population-acquisition:v1", payload["population_acquisition_version"])
        self.assertEqual(1, payload["planned_jobs"])
        after = {name: self.pb.client.records(name) for name in before}
        self.assertEqual(before, after, "verify mode must not write any canonical record")

    def test_verify_is_resumable_and_audit_reads_the_same_run_offline(self):
        first = self.cli("--mode", "verify", "--cycle", "2026-09")
        self.assertIn(first.returncode, (0, 4), first.stderr)
        run_id = json.loads(first.stdout)["run_id"]
        again = self.cli("--mode", "verify", "--cycle", "2026-09")
        self.assertEqual(run_id, json.loads(again.stdout)["run_id"], "same cycle must resume one run")
        audit = run_cli("--mode", "offline-audit", "--cycle", "2026-09", "--jobs-root", self.tmp.name)
        self.assertIn(audit.returncode, (0, 4), audit.stderr)
        self.assertEqual(run_id, json.loads(audit.stdout)["run_id"])

    def test_batch_only_narrows_the_pocketbase_population(self):
        unknown = self.cli("--mode", "verify", "--cycle", "2026-10", "--batch", "notarealrecordid")
        self.assertEqual(1, unknown.returncode)
        self.assertIn("unknown batch organisation", unknown.stderr)
        narrowed = self.cli("--mode", "verify", "--cycle", "2026-11", "--batch", self.company["id"])
        self.assertIn(narrowed.returncode, (0, 4), narrowed.stderr)
        self.assertEqual(1, json.loads(narrowed.stdout)["planned_jobs"])

    def test_unmigrated_schema_fails_closed_before_planning(self):
        bare = Fixture()
        self.addCleanup(bare.close)
        bare.seed([{"name": "full_name", "type": "text"}], [])
        result = run_cli("--mode", "verify", "--cycle", "2026-09", "--jobs-root", self.tmp.name,
                         "--pb-url", bare.url, "--config-sha256", CONFIG_SHA,
                         env={"TALENT_PB_TOKEN": bare.token})
        self.assertEqual(1, result.returncode)
        self.assertIn("unsupported PocketBase schema", result.stderr)


if __name__ == "__main__":
    unittest.main()
