"""Exact operator execution receipts; no live Compose or approval replay."""
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from dataclasses import replace
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, ResolvedOperation, Role, Scope
import unittest
from unittest.mock import patch

from homelab_commander.compose import Compose
from homelab_commander.server import Server, configured_registry
from homelab_commander.tune_apply_jobs import TuneApplyError, TuneApplyJobs, OPERATION

ID = "a" * 64
OLD_IMAGE = "sha256:" + "b" * 64
DIGEST = "sha256:" + "c" * 64
PARAMS = {"target": "engine", "project": "lab", "service": "web",
          "expected_containers": [ID], "expected_image_id": OLD_IMAGE,
          "reference": "docker.io/library/nginx@" + DIGEST}


class FixturePolicy:
    def __init__(self, identity="operator", action="container.update", role="operator"):
        self.actor = Actor(identity, Role(role))
        self.action = action
        self.requests = []

    def bind(self, path, *, deny=False):
        store = PolicyStore(Path(path) / "policy.sqlite")
        self.adapter = DecisionAdapter(store)
        if deny:
            store.set_action(self.actor, 0, "container.update", forbidden=True)
        self.guard = InvocationPolicy(self.adapter, self.actor,
                                      lambda binding, params: ResolvedOperation(Scope.CONNECTED_SYSTEM, params.get("target")))

    def request(self, binding, parameters):
        self.requests.append((binding.id, parameters))
        request = self.guard.request(binding, parameters)
        # A deliberately incorrect mapping is a separate negative fixture.
        return replace(request, actions=(self.action,)) if self.action != "container.update" else request


def fixture_server(path, policy, *, deny=False):
    config = Path(path) / "targets.json"
    compose = Path(path) / "compose.yaml"
    compose.write_text("services:\n  web:\n    image: nginx:stable\n")
    config.write_text(json.dumps({"engine": {"socket": "/tmp/fixture-engine.sock", "compose_project": "lab",
                                             "compose_file": str(compose)}}))
    config.chmod(0o600)
    registry = configured_registry({"HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": str(config)})
    server = Server(None, policy.actor.identity, registry=registry, audit=StringIO(),
                    local_tools=frozenset(registry),
                    local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only))
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "fixture", "version": "1"}}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    policy.bind(path, deny=deny)
    server.invocation_policy = policy
    # Observe the real private operator entry point; no public MCP replay.
    server.deliberate_calls = []
    real_invoke = server.invoke_operator
    def invoke_operator(operation, parameters):
        server.deliberate_calls.append((operation, parameters))
        assert operation == OPERATION and policy.actor.role is Role.OPERATOR
        return real_invoke(operation, parameters)
    server.invoke_operator = invoke_operator
    return server


def wait_result(jobs, receipt):
    for _ in range(100):
        result = jobs.status(receipt)
        if result["status"] not in {"queued", "running"}:
            return result
        time.sleep(0.01)
    raise AssertionError("Tune fixture did not complete")


class TuneApplyJobsTests(unittest.TestCase):
    def test_exact_receipt_duplicate_and_registered_dispatch(self):
        with TemporaryDirectory() as temp:
            policy = FixturePolicy()
            server = fixture_server(temp, policy)
            jobs = TuneApplyJobs.for_operator_server(Path(temp) / "receipts.sqlite", server)
            try:
                calls = []
                started, release = threading.Event(), threading.Event()

                def apply(compose, **args):
                    calls.append(args)
                    started.set()
                    release.wait(5)
                    return {"outcome": "applied", "service": "web", "reference": PARAMS["reference"]}
                with patch.object(Compose, "update_service", apply):
                    receipt = jobs.prepare(PARAMS)
                    self.assertEqual(jobs.status(receipt)["status"], "prepared")
                    self.assertEqual(calls, [])
                    self.assertEqual(jobs.submit(receipt), receipt)
                    self.assertTrue(started.wait(3))
                    self.assertEqual(jobs.submit(receipt), receipt)
                    self.assertEqual(jobs.status(receipt)["status"], "running")
                    release.set()
                    self.assertEqual(wait_result(jobs, receipt)["status"], "applied")
                    self.assertEqual(jobs.submit(receipt), receipt)
                self.assertEqual(calls, [{k: v for k, v in PARAMS.items() if k != "target"}])
                self.assertEqual(server.deliberate_calls, [(OPERATION, PARAMS)])
            finally:
                jobs.close()

    def test_policy_denied_and_wrong_mapping_no_execution(self):
        with TemporaryDirectory() as temp:
            policy = FixturePolicy()
            server = fixture_server(temp, policy, deny=True)
            jobs = TuneApplyJobs.for_operator_server(Path(temp) / "receipts.sqlite", server)
            try:
                with patch.object(Compose, "update_service") as apply:
                    receipt = jobs.prepare(PARAMS)
                    jobs.submit(receipt)
                    self.assertEqual(wait_result(jobs, receipt)["status"], "denied")
                    apply.assert_not_called()
                policy.action = "api.mutate"
                with self.assertRaises(TuneApplyError):
                    jobs.prepare(PARAMS)
            finally:
                jobs.close()

    def test_restart_unknown_running_receipt_not_replayed(self):
        with TemporaryDirectory() as temp:
            server = fixture_server(temp, FixturePolicy())
            path = Path(temp) / "receipts.sqlite"
            jobs = TuneApplyJobs.for_operator_server(path, server)
            receipt = jobs.prepare(PARAMS)
            jobs.close()
            with sqlite3.connect(path) as db:
                db.execute("UPDATE tune_apply_receipt SET state='running' WHERE id=?", (receipt,))
            restarted = TuneApplyJobs.for_operator_server(path, server)
            try:
                self.assertEqual(restarted.status(receipt)["status"], "unconfirmed")
                restarted.submit(receipt)
                self.assertEqual(restarted.status(receipt)["status"], "unconfirmed")
                self.assertEqual(server.deliberate_calls, [])
            finally:
                restarted.close()
            other = TuneApplyJobs.for_operator_server(path, fixture_server(temp, FixturePolicy("other")))
            try:
                with self.assertRaises(TuneApplyError):
                    other.status(receipt)
                with self.assertRaises(TuneApplyError):
                    other.submit(receipt)
            finally:
                other.close()
