"""Characterize registered invocation stage order before extracting it."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from homelab_commander.audit import AuditError
from homelab_commander.policy import parse_policy
from homelab_commander.policy_runtime import Actor, Outcome, Request, Role, Scope
from homelab_commander.host_client import (_file_write_effect, _file_expected_target,
                                           _host_exec_pinned_agent)
from homelab_commander.server import Server
from homelab_commander.tools import Tool


ACTION = "docker_start_container"
OPERATION = f"docker.{ACTION}"
POLICY = parse_policy({"version": 1, "identities": {"alice": {"tools": [ACTION]}}})
ARGS = {"target": "fixture", "n": 1}


class InvocationContractTests(unittest.TestCase):
    def make_call(self, outcome=Outcome.ALLOW, *, fail_audit=None,
                  grant=True, consume=True, handler_error=False, park=False,
                  approval_class="write", validate_arguments=None):
        trace = []

        def emit(record):
            event = record["outcome"]
            trace.append(event)
            if event == fail_audit:
                raise AuditError("fixture audit failure")

        request = SimpleNamespace(target="fixture")

        def resolve(binding, parameters):
            trace.append("resolve")
            self.assertEqual(binding.id, OPERATION)
            self.assertEqual(parameters, ARGS)
            return request

        def decide(value, **kwargs):
            trace.append("decide")
            self.assertIs(value, request)
            return outcome

        def find(identity, action, cls, args):
            trace.append("find")
            self.assertEqual((identity, action, cls, args), ("alice", ACTION, "write", ARGS))
            return SimpleNamespace(id="a" * 32) if grant else None

        def burn(value):
            trace.append("consume")
            self.assertEqual(value.id, "a" * 32)
            return consume

        def handler(args):
            trace.append("handler")
            self.assertEqual(args, ARGS)
            if handler_error:
                raise RuntimeError("internal detail")
            return "fixture result"

        def park_job(value, parameters):
            trace.append("park")
            self.assertIs(value, request)
            self.assertEqual(parameters, ARGS)
            return "b" * 32

        tool = Tool(ACTION, "action fixture", {"type": "object", "properties": {"target": {}}},
                    handler, read_only=False, approval_class=approval_class,
                    validate_arguments=validate_arguments)
        server = Server(POLICY, "alice", registry={ACTION: tool},
                        audit=SimpleNamespace(emit=emit),
                        approvals=SimpleNamespace(find=find, consume=burn),
                        invocation_policy=SimpleNamespace(request=resolve,
                            adapter=SimpleNamespace(decide=decide)),
                        semantic_approval_queue=SimpleNamespace(park=park_job) if park else None)
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "operation_execute", "arguments": {
                "operation": OPERATION, "parameters": ARGS}}})["result"]
        return trace, response

    def test_semantic_decision_precedes_separate_legacy_grant(self):
        for decision, park, expected in (
            (Outcome.ASK, True, ["resolve", "decide", "approval-denied", "park"]),
            (Outcome.DENY, False, ["resolve", "decide", "denied"]),
            (Outcome.ALLOW, False, ["resolve", "decide", "find", "authorized", "consume",
                                    "approval-consumed", "handler", "ok"]),
        ):
            with self.subTest(decision=decision):
                trace, result = self.make_call(decision, park=park)
                self.assertEqual(trace, expected)
                self.assertEqual(result["isError"], decision is not Outcome.ALLOW)

    def test_grant_refusal_and_audit_failure_never_move_effect_earlier(self):
        base = ["resolve", "decide", "find"]
        for options, suffix in (
            ({"grant": False}, ["approval-denied"]),
            ({"fail_audit": "authorized"}, ["authorized"]),
            ({"consume": False}, ["authorized", "consume", "approval-denied"]),
            ({"fail_audit": "approval-consumed"}, ["authorized", "consume", "approval-consumed"]),
            ({"fail_audit": "ok"}, ["authorized", "consume", "approval-consumed", "handler", "ok"]),
            ({"handler_error": True}, ["authorized", "consume", "approval-consumed", "handler", "error"]),
        ):
            with self.subTest(options=options):
                trace, result = self.make_call(**options)
                self.assertEqual(trace, base + suffix)
                self.assertTrue(result["isError"])
                self.assertNotIn("fixture result", str(result))
                self.assertNotIn("internal detail", str(result))


    def test_legacy_approval_class_preserves_validation_exception(self):
        # The dispatcher-level validator is bypassed for legacy approval-class
        # tools. The independent semantic policy, grant and durable audit gates
        # still apply. In this synthetic fixture the validator must not run.
        calls = []

        def reject(args):
            calls.append(args)
            return False

        trace, result = self.make_call(validate_arguments=reject)
        self.assertEqual(calls, [])
        self.assertEqual(trace, ["resolve", "decide", "find", "authorized", "consume",
                                 "approval-consumed", "handler", "ok"])
        self.assertFalse(result["isError"])

        # The same invalid arguments without a legacy approval class are
        # rejected before resolving semantic policy or invoking the handler.
        trace, result = self.make_call(approval_class=None, validate_arguments=reject)
        self.assertEqual(calls, [ARGS])
        self.assertEqual(trace, ["invalid-arguments"])
        self.assertTrue(result["isError"])
        trace, result = self.make_call(approval_class=None)
        self.assertEqual(trace, ["invalid-arguments"])
        self.assertTrue(result["isError"])


class InvocationContextCleanupTests(unittest.TestCase):
    def exercise_failure(self, *, operation, public_tool, parameters, expected):
        trace = []
        actor = Actor("client:fixture", Role.EXTERNAL)
        file_target = "host:file-fixture"
        compose_target = "remote-compose:agent:compose-fixture|stack-fixture"

        def context():
            return (_file_write_effect.get(), _file_expected_target.get(),
                    _host_exec_pinned_agent.get())

        def resolve(binding, params):
            target = {"host-agent.file_write": file_target,
                      "compose.compose_apply_stack": compose_target,
                      OPERATION: "host:another-fixture"}[binding.id]
            actions = ("file.change",) if binding.id == "host-agent.file_write" else ()
            return Request(actor, Scope.CONNECTED_SYSTEM, binding.id, target, "c" * 64, actions)

        def decide(request, **kwargs):
            trace.append(("policy", request.operation_id, request.actions))
            return Outcome.ALLOW

        def observe_effect(target, path):
            self.assertEqual((target, path), ("file-fixture", "/fixture/file"))
            trace.append(("observe", context()))
            return "create"

        def fail_handler(args):
            trace.append(("failing handler", context()))
            raise RuntimeError("private fixture handler exception")

        def following_handler(args):
            trace.append(("following handler", context()))
            return "following invocation result"

        schema = {"type": "object"}
        tool = Tool("api_write", "fixture write", schema, fail_handler,
                    read_only=False, validate_arguments=lambda args: set(args) == {
                        "provider", "resource", "parameters"},
                    operation_descriptors=(("host-agent", "file_write", "file fixture", schema),
                                           ("compose", "compose_apply_stack", "compose fixture", schema)))
        following = Tool(ACTION, "subsequent action fixture", schema, following_handler,
                         read_only=False, validate_arguments=lambda args: args == ARGS)
        registry = {"api_write": tool, ACTION: following}
        server = Server(None, registry=registry, audit=SimpleNamespace(
            emit=lambda record: trace.append(("audit", record["outcome"]))),
            local_tools=frozenset(registry), local_writes=frozenset(registry),
            invocation_policy=SimpleNamespace(request=resolve, adapter=SimpleNamespace(decide=decide)))
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def invoke(id, public_tool, operation, parameters):
            return server.handle({"jsonrpc": "2.0", "id": id, "method": "tools/call",
                "params": {"name": public_tool, "arguments": {
                    "operation": operation, "parameters": parameters}}})["result"]

        self.assertEqual(context(), (None, None, None))
        with patch("homelab_commander.host_client.discover_file_effect",
                   side_effect=observe_effect):
            failed = invoke(1, public_tool, operation, parameters)
            self.assertTrue(failed["isError"])
            self.assertNotIn("private fixture handler exception", str(failed))
            self.assertIn(("failing handler", expected), trace)
            self.assertIn(("audit", "error"), trace)
            self.assertEqual(context(), (None, None, None))

            succeeded = invoke(2, "operation_execute", OPERATION, ARGS)
            self.assertFalse(succeeded["isError"], succeeded)
            self.assertIn("following invocation result", str(succeeded))
            self.assertIn(("following handler", (None, None, None)), trace)
            self.assertEqual(context(), (None, None, None))
        return trace

    def test_file_handler_exception_clears_effect_and_resolved_target(self):
        trace = self.exercise_failure(operation="host-agent.file_write",
            public_tool="operation_transfer", parameters={"target": "file-fixture", "path": "/fixture/file"},
            expected=("create", "host:file-fixture", None))
        self.assertIn(("observe", (None, "host:file-fixture", None)), trace)
        self.assertIn(("policy", "host-agent.file_write", ("file.create",)), trace)

    def test_remote_compose_exception_clears_target_and_pinned_agent(self):
        trace = self.exercise_failure(operation="compose.compose_apply_stack",
            public_tool="operation_configure", parameters={"target": "compose-fixture"},
            expected=(None, "agent:compose-fixture", "compose-fixture"))
        self.assertEqual(trace.count(("policy", "compose.compose_apply_stack", ())), 2)
