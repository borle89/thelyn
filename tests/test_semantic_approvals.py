"""Semantic queue persistence and actual MCP continuation, no external infrastructure."""
import io
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from homelab_commander.api_tools import bindings
from homelab_commander.policy_runtime import (
    Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role,
)
from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.semantic_approvals import ContinuationError, SemanticApprovalQueue
from homelab_commander.server import Server
from homelab_commander.targets import current_target, target_tool
from homelab_commander.tools import Tool
from homelab_commander.approvals import MAX_TTL_SECONDS


CLIENT = Actor("client:fixture", Role.EXTERNAL)
OTHER = Actor("client:other", Role.EXTERNAL)
OPERATOR = Actor("operator:fixture", Role.OPERATOR)


class QueueContinuationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.now = 100
        self.store = PolicyStore(self.folder / "policy.sqlite", clock=lambda:self.now)
        self.queue = SemanticApprovalQueue(self.folder / "requests.sqlite", clock=lambda:self.now)
        self.calls = []
        def action(args):
            self.calls.append((current_target("proxmox")["name"],args["action"]))
            return json.dumps({"executed": True})
        tool = Tool("proxmox_guest_power","Fixture",{
            "type":"object","properties":{"action":{"enum":["start"]}},
            "required":["action"],"additionalProperties":False},action,read_only=False,
            validate_arguments=lambda args:args=={"action":"start"})
        self.tool = target_tool(tool,"proxmox",{"alpha":{"name":"first"},"beta":{"name":"second"}})
        self.registry = {self.tool.name:self.tool}
        self.binding = next(iter(bindings(self.registry).values()))
        self.parameters = {"target":"beta","action":"start"}

    def server(self, actor=CLIENT, *, queue=None, resolver=None, admitted=True):
        guard = InvocationPolicy(DecisionAdapter(self.store), actor, resolver or configured_resolver())
        s = Server(None,registry=self.registry,audit=io.StringIO(),
                   local_tools=frozenset(self.registry) if admitted else frozenset(),
                   local_writes=frozenset(self.registry),
                   invocation_policy=guard,semantic_approval_queue=queue or self.queue)
        s.handle({"jsonrpc":"2.0","id":0,"method":"initialize","params":{
            "protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"fixture","version":"1"}}})
        s.handle({"jsonrpc":"2.0","method":"notifications/initialized"})
        return s

    def request(self, s, parameters=None):
        response=s.handle({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
            "name":self.binding.tool,"arguments":{"operation":self.binding.id,
            "parameters": parameters or self.parameters}}})["result"]
        self.assertTrue(response["isError"])
        return json.loads(response["content"][0]["text"])["job_id"]

    def test_durable_request_approve_resume_once_after_restart(self):
        server=self.server()
        job=self.request(server)
        self.assertEqual(self.request(server),job)
        self.assertEqual(self.calls,[])
        queue=SemanticApprovalQueue(self.folder/"requests.sqlite",clock=lambda:self.now)
        pending=queue.waiting(OPERATOR)
        self.assertEqual(len(pending),1)
        self.assertEqual(pending[0]["target"],"proxmox:beta")
        self.assertNotIn("arguments",pending[0])
        self.assertEqual(queue.status(OTHER,job),None)
        self.assertIsNone(self.server(OTHER,queue=queue).resume_semantic_approval(job))
        self.assertTrue(queue.decide(OPERATOR,job,approve=True))
        self.assertFalse(queue.decide(OPERATOR,job,approve=True))
        self.assertEqual(self.calls,[])
        resumed=self.server(queue=queue).resume_semantic_approval(job)
        self.assertFalse(resumed["isError"])
        self.assertEqual(self.calls,[("second","start")])
        self.assertIsNone(self.server(queue=queue).resume_semantic_approval(job))
        self.assertEqual(queue.status(CLIENT,job)["state"],"completed")
        self.assertEqual(self.calls,[("second","start")])

    def test_declined_expired_and_self_approval(self):
        server=self.server()
        job=self.request(server)
        with self.assertRaises(ContinuationError):
            self.queue.decide(CLIENT,job,approve=True)
        with self.assertRaises(ContinuationError):
            self.queue.decide(Actor(CLIENT.identity,Role.OPERATOR),job,approve=True)
        self.assertTrue(self.queue.decide(OPERATOR,job,approve=False))
        self.assertIsNone(server.resume_semantic_approval(job))
        self.assertEqual(self.queue.status(CLIENT,job)["state"],"denied")
        job2=self.request(server)
        self.assertNotEqual(job2,job)
        self.assertTrue(self.queue.decide(OPERATOR,job2,approve=True))
        self.now += MAX_TTL_SECONDS
        self.assertIsNone(server.resume_semantic_approval(job2))
        self.assertEqual(self.queue.status(CLIENT,job2)["state"],"expired")
        job3=self.request(server)
        self.now += MAX_TTL_SECONDS
        self.assertFalse(self.queue.decide(OPERATOR,job3,approve=True))
        self.assertEqual(self.queue.status(CLIENT,job3)["state"],"expired")
        self.assertEqual(self.calls,[])

    def test_forbidden_revoked_and_target_changed_after_approval(self):
        server=self.server()
        job=self.request(server)
        self.queue.decide(OPERATOR,job,approve=True)
        s=self.store.set_action(OPERATOR,0,"guest.start",forbidden=True)
        self.assertIn("operation forbidden",server.resume_semantic_approval(job)["content"][0]["text"])
        self.assertEqual(self.queue.status(CLIENT,job)["state"],"failed")
        self.store.set_action(OPERATOR,s.revision,"guest.start",forbidden=False)
        job2=self.request(server)
        self.queue.decide(OPERATOR,job2,approve=True)
        self.assertTrue(self.server(admitted=False).resume_semantic_approval(job2)["isError"])
        job3=self.request(server)
        self.queue.decide(OPERATOR,job3,approve=True)
        from homelab_commander.policy_runtime import ResolvedOperation, Scope
        changed=lambda binding,args: ResolvedOperation(Scope.CONNECTED_SYSTEM,"proxmox:changed")
        # Even if the newly resolved action needs no approval, the old grant
        # can never authorize a different target.
        current=self.store.snapshot()
        self.store.set_action(OPERATOR,current.revision,"guest.start",ask=False)
        result=self.server(resolver=changed).resume_semantic_approval(job3)
        self.assertTrue(result["isError"])
        self.assertIn("no longer matches",result["content"][0]["text"])
        self.assertEqual(self.calls,[])

    def test_atomic_claim_and_uncertain_restart_not_replayed(self):
        job=self.request(self.server())
        self.queue.decide(OPERATOR,job,approve=True)
        def claim():
            q=SemanticApprovalQueue(self.folder/"requests.sqlite",clock=lambda:self.now)
            return q.claim(CLIENT,job)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(lambda _:claim(),range(2)))
        self.assertEqual(sum(r is not None for r in outcomes),1)
        # Simulate crash after claim but before recording outcome; no replay.
        restarted=SemanticApprovalQueue(self.folder/"requests.sqlite",clock=lambda:self.now)
        self.assertEqual(restarted.status(CLIENT,job)["state"],"started")
        self.assertIsNone(self.server(queue=restarted).resume_semantic_approval(job))
        self.assertEqual(self.calls,[])


    def transitions(self):
        with closing(sqlite3.connect(self.folder/"requests.sqlite")) as db, db:
            return db.execute("SELECT request_id,kind,occurred,expires,action "
                              "FROM semantic_transitions ORDER BY seq").fetchall()

    def test_outgoing_evidence_records_actual_transitions_without_private_arguments(self):
        server=self.server()
        job=self.request(server)
        self.assertEqual(self.request(server),job)
        self.now += 1
        self.assertTrue(self.queue.decide(OPERATOR,job,approve=True))
        self.assertFalse(self.queue.decide(OPERATOR,job,approve=True))
        self.assertFalse(server.resume_semantic_approval(job)["isError"])
        self.assertEqual(self.queue.status(CLIENT,job)["state"],"completed")
        denied=self.request(server)
        self.assertTrue(self.queue.decide(OPERATOR,denied,approve=False))
        expired=self.request(server)
        self.now += MAX_TTL_SECONDS+3
        self.assertEqual(self.queue.status(CLIENT,expired)["state"],"expired")
        rows=self.transitions()
        self.assertEqual([(r[0],r[1]) for r in rows],
                         [(job,"requested"),(job,"granted"),(denied,"requested"),
                          (denied,"denied"),(expired,"requested"),(expired,"expired")])
        self.assertGreater(rows[-1][2],rows[-1][3])
        self.assertEqual(rows[1][2],101)
        self.assertNotIn("beta",str(rows))
        self.assertNotIn("client:fixture",str(rows))
        self.assertNotIn("operator:fixture",str(rows))
        self.assertEqual(self.calls,[("second","start")])
        restarted=SemanticApprovalQueue(self.folder/"requests.sqlite",clock=lambda:self.now)
        self.assertEqual(restarted.status(CLIENT,expired)["state"],"expired")
        self.assertEqual(self.transitions(),rows)

    def test_ledger_migration_no_inferred_history_and_transaction_rollback(self):
        server=self.server()
        job=self.request(server)
        # Model an existing database before the evidence schema was added.
        with closing(sqlite3.connect(self.folder/"requests.sqlite")) as db, db:
            db.execute("DROP TABLE semantic_transitions")
        queue=SemanticApprovalQueue(self.folder/"requests.sqlite",clock=lambda:self.now)
        self.assertEqual(self.transitions(),[])
        with patch.object(queue,"_transition",side_effect=sqlite3.OperationalError("simulated failure")):
            with self.assertRaises(ContinuationError):
                queue.decide(OPERATOR,job,approve=True)
        self.assertEqual(queue.status(CLIENT,job)["state"],"waiting")
        self.assertEqual(self.transitions(),[])
        self.assertTrue(queue.decide(OPERATOR,job,approve=True))
        self.assertEqual([(r[0],r[1]) for r in self.transitions()],[(job,"granted")])


if __name__=="__main__":
    unittest.main()
