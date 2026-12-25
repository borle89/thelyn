"""Periodic History runtime, restart checkpoints and source discovery."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from homelab_commander import history
from homelab_commander.history_store import Store
from homelab_commander.history_worker import discover, cycle
from homelab_commander.webhooks import CONFIG, Inbox


class HistoryWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = Store(self.folder / "history.sqlite")
        self.inbox = Inbox(self.folder / "inbox.sqlite")
        self.inbox.initialize()
        self.cfg = self.folder / "webhook.json"
        self.cfg.write_text(json.dumps({"inbox": str(self.inbox.path), "routes": {"fixture": {}, "untyped": {}}}))
        self.cfg.chmod(0o600)
        self.audit = self.folder / "events.jsonl"
        self.now = datetime.now(timezone.utc)

    def send(self, ident):
        self.inbox.append("fixture", None, json.dumps({"monitor": {"id": ident, "name": "DNS-" + str(ident),
                                                                      "password": "private-value"},
                                                       "heartbeat": {"status": 0, "msg": "timeout"}}).encode())

    def audit_line(self, seq, *, days=0):
        return json.dumps(dict(v=1, run="run", seq=seq, ts=(self.now - timedelta(days=days)).isoformat(),
                               event="tools/call", tool="operation_query", identity="operator",
                               target="server-" + str(seq), outcome="ok", secret="raw-private"))

    def wait_for(self, predicate, *, timeout=30):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            try:
                if predicate():
                    return
            except (OSError, sqlite3.Error):
                pass
            time.sleep(.1)
        self.fail("History worker did not reach expected state")

    def test_existing_source_discovery_without_guessing_legacy_formats(self):
        links = self.folder / "agents.json"
        links.write_text(json.dumps({"alpha": "id1", "alias": "id1", "beta": "id2"}))
        env = {CONFIG: str(self.cfg), "HOMELAB_COMMANDER_AGENT_LINKS": str(links)}
        agents, routes, identity, statuses = discover(env, explicit_agents=["alpha"],
                                                       explicit_routes=[("fixture", "kuma")])
        self.assertEqual(agents, ["alpha", "beta"])
        self.assertEqual(routes, [("fixture", "kuma")])
        self.assertEqual(statuses["webhook:untyped"], "legacy format not selected")
        self.assertEqual(statuses["webhook-discovery"], "available")
        self.assertIsNotNone(identity)

    def test_real_periodic_loop_restart_and_retention(self):
        first_line = self.audit_line(1)
        partial = self.audit_line(2)
        self.audit.write_text(self.audit_line(99, days=95) + "\n" + first_line + "\n" + partial[:30])
        self.send(1)
        self.store.save_events([history.record((self.now - timedelta(days=95)).isoformat(), "commander",
                                               "audit", None, None, "expired", "ok")])
        self.store.save_measurement("agent", "host", "load", "ratio", "old-sample",
                                    (self.now - timedelta(days=10)).isoformat(), 3)
        env = dict(os.environ, **{CONFIG: str(self.cfg)})
        env.pop("HOMELAB_COMMANDER_AGENT_LINKS", None)
        env.pop("HOMELAB_COMMANDER_AUDIT_FILE", None)
        cmd = [sys.executable, "-m", "homelab_commander.history_worker", "--db", str(self.store.path),
               "--interval-seconds", ".2", "--audit", str(self.audit), "--route", "fixture", "kuma"]
        log = self.folder / "worker.log"
        with log.open("w+") as stream:
            process = subprocess.Popen(cmd, env=env, stdout=stream, stderr=stream)
            try:
                # Wait for the complete first cycle, not merely a row count:
                # the seeded expired event can still be present mid-cycle.
                self.wait_for(lambda: {row["target"] for row in self.store.page({})[0]} == {"server-1", "DNS-1"} and
                              any(row["source"] == "audit" and "partial" in row["status"]
                                  for row in self.store.collection_status()))
                original = self.audit.read_bytes()
                with self.audit.open("a") as out:
                    out.write(partial[30:] + "\n")
                self.send(2)
                self.wait_for(lambda: {row["target"] for row in self.store.page({})[0]} ==
                              {"server-1", "server-2", "DNS-1", "DNS-2"} and
                              self.store.progress("audit")["offset"] == self.audit.stat().st_size and
                              self.store.progress("webhook:fixture")["after"] >= 2)
                self.assertTrue(self.audit.read_bytes().startswith(original))
            finally:
                process.terminate()
                process.wait(timeout=30)
            self.assertEqual(process.returncode, 0)
        self.assertNotIn("private-value", log.read_text())
        self.assertEqual(self.store.metric_buckets("agent", "host", "load", "ratio")[0]["seconds"], 3600)
        old_file = self.folder / "events.old"
        self.audit.rename(old_file)
        old_content = old_file.read_bytes()
        self.audit.write_text(self.audit_line(3) + "\n")
        self.send(3)
        restarted = subprocess.run(cmd + ["--once"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(restarted.returncode, 0, restarted.stderr + restarted.stdout)
        self.assertEqual(len(self.store.page({})[0]), 6, (self.store.page({})[0], restarted.stdout,
                                                          self.store.progress("audit"), self.store.progress("webhook:fixture")))
        self.assertEqual({row["target"] for row in self.store.page({})[0]},
                         {"server-1", "server-2", "server-3", "DNS-1", "DNS-2", "DNS-3"})
        checkpoint = self.store.progress("webhook:fixture")["after"]
        again = subprocess.run(cmd + ["--once"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(again.returncode, 0, again.stderr + again.stdout)
        self.assertEqual(json.loads(again.stdout)["inserted"], 0)
        self.assertEqual(self.store.progress("webhook:fixture")["after"], checkpoint)
        self.assertEqual(old_file.read_bytes(), old_content)
        self.assertEqual(self.audit.read_text(), self.audit_line(3) + "\n")
        status = subprocess.run(cmd + ["--status"], env=env, capture_output=True, text=True, check=True, timeout=30)
        coverage = {item["source"]: item for item in json.loads(status.stdout)}
        self.assertIsNotNone(coverage["webhook:fixture"]["last_success_at"])
        self.assertEqual(coverage["webhook:untyped"]["status"], "legacy format not selected")

    def test_unavailable_source_retried_without_erasing_progress(self):
        env = {CONFIG: str(self.cfg)}
        calls = []
        def read(args):
            calls.append(args)
            if len(calls) == 1:
                return {"route": "fixture", "source_format": "kuma", "events": [
                    {"received_at": self.now.isoformat(), "name": "dns", "state": "down",
                     "check_id": "id", "receipt_id": "r1", "sequence": 123}], "next_after": None}
            if len(calls) == 2:
                raise ValueError("fixture failure")
            return {"route": "fixture", "source_format": "kuma", "events": [], "next_after": None}
        first = cycle(self.store, environ=env, routes=[("fixture", "kuma")], read=read)
        self.assertEqual(first["inserted"], 1)
        second = cycle(self.store, environ=env, routes=[("fixture", "kuma")], read=read)
        self.assertEqual(second["sources"]["webhook:fixture"], "incomplete or unavailable")
        self.assertEqual(self.store.progress("webhook:fixture")["after"], 123)
        third = cycle(self.store, environ=env, routes=[("fixture", "kuma")], read=read)
        self.assertEqual(third["sources"]["webhook:fixture"], "available")
        self.assertEqual(calls[-1]["parameters"]["after"], 123)


    def test_actual_semantic_decisions_project_once_without_raw_queue(self):
        from homelab_commander.policy_runtime import Actor,Role,Request,Scope
        from homelab_commander.policy_startup import PolicyRuntime,STATE_ENV
        from homelab_commander import history_approvals
        from threading import Event
        now = datetime.now(timezone.utc)
        runtime = PolicyRuntime(self.folder/"semantic",clock=lambda:int(now.timestamp()))
        actor = Actor("private-client",Role.EXTERNAL)
        operator = Actor("private-human",Role.OPERATOR)
        from homelab_commander.approvals import params_digest
        for approve in (True,False):
            parameters = {"secret":"never-export","fixture":approve}
            request = Request(actor,Scope.CONNECTED_SYSTEM,"fixture.change","internal-target",params_digest(parameters),("external.api",))
            job = runtime.queue.park(request,parameters)
            self.assertTrue(runtime.queue.decide(operator,job,approve=approve))
        env = {STATE_ENV:str(runtime.directory)}
        first = cycle(self.store,environ=env,read=lambda _:self.fail("Unexpected live read"))
        self.assertEqual(first["inserted"],2)
        second = cycle(self.store,environ=env,read=lambda _:self.fail("Unexpected live read"))
        self.assertEqual(second["inserted"],0)
        rows,_ = self.store.page({"kind":"approval"})
        self.assertEqual({row["outcome"] for row in rows},{"granted","denied"})
        self.assertTrue(all(row["actor"] is None and row["target"] is None for row in rows))
        self.assertTrue(all(row["source"]=="policy-approvals" for row in rows))
        self.assertNotIn("never-export",json.dumps(rows))
        self.assertNotIn("internal-target",json.dumps(rows))
        self.assertNotIn("private-client",json.dumps(rows))
