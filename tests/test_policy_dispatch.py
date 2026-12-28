"""Exercise the actual six-tool dispatcher and Web update route with trusted wiring."""
from dataclasses import replace
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.agent_update import update_api_operations
from homelab_commander.api_tools import api_tools
from homelab_commander.policy_runtime import (
    Actor, DecisionAdapter, InvocationPolicy, PolicyStore, ResolvedOperation, Role, Scope,
)
from homelab_commander.server import Server
from homelab_commander.tools import Tool, REGISTRY
from homelab_commander.web_ui import OperatorAuth, make_server


OPERATOR = Actor("operator:fixture", Role.OPERATOR)
CLIENT = Actor("client:fixture", Role.EXTERNAL)


class InvocationPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = PolicyStore(Path(self.temp.name) / "policy.sqlite")
        self.adapter = DecisionAdapter(self.store)
        self.calls = []
        self.resolved = []
        self.job = "a" * 32

        def start(agent_id, version):
            self.calls.append(("start", agent_id, version))
            return {"status": "queued", "job_id": self.job}

        def status(agent_id, job_id):
            self.calls.append(("status", agent_id, job_id))
            return {"status": "awaiting_reconnect"}

        self.actions = (start, status)
        providers = {"host-agent": update_api_operations(self.actions)}
        self.registry = {t.name: t for t in api_tools(Tool, providers)}

    def guard(self, actor):
        def resolve(binding, params):
            # Synthetic provider target table, not a live gateway. The same
            # canonical target table is used for both real entry-point tests.
            self.resolved.append((binding.id, dict(params)))
            if params.get("agent_id") != "lab-agent":
                raise ValueError("unresolved fixture target")
            return ResolvedOperation(Scope.CONNECTED_SYSTEM, "fixture-agent")
        return InvocationPolicy(self.adapter, actor, resolve)

    def mcp(self, guard=None, *, admitted=True):
        server = Server(None, registry=self.registry, audit=StringIO(),
                        local_tools=frozenset(self.registry) if admitted else frozenset(),
                        local_writes=frozenset(self.registry), invocation_policy=guard)
        server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        def invoke(operation="host-agent.update", tool="operation_execute", parameters=None):
            return server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool, "arguments": {"operation": operation,
                "parameters": parameters if parameters is not None else {
                    "agent_id": "lab-agent", "version": "v1.1.0"}}}})["result"]
        return server, invoke

    def test_existing_mcp_admission_and_argument_validation_still_first(self):
        server, invoke = self.mcp(self.guard(CLIENT), admitted=False)
        route = next(b.tool for b in server.operation_bindings.values() if b.id == "host-agent.update")
        self.assertTrue(invoke(tool=route)["isError"])
        self.assertEqual(self.resolved, [])
        _, invoke = self.mcp(self.guard(CLIENT))
        self.assertTrue(invoke(tool=route, parameters={"agent_id": "lab-agent", "version": "latest"})["isError"])
        self.assertEqual(self.resolved, [])
        self.assertEqual(self.calls, [])

    def test_mcp_ask_allow_deny_read_and_unresolved(self):
        server, invoke = self.mcp(self.guard(CLIENT))
        names = {t["name"] for t in server.handle({"jsonrpc":"2.0", "id":3,
                  "method":"tools/list"})["result"]["tools"]}
        self.assertEqual(names, {"operation_discover", "operation_query", "operation_execute",
                                 "operation_transfer", "operation_job", "operation_configure"})
        update_binding = next(b for b in server.operation_bindings.values()
                              if b.id == "host-agent.update")
        def update(**kw):
            return invoke(tool=update_binding.tool, **kw)
        self.assertIn("approval required", update()["content"][0]["text"])
        self.assertEqual(self.calls, [])
        state = self.store.set_action(OPERATOR, 0, "package.update", ask=False)
        self.assertFalse(update()["isError"])
        self.assertEqual(self.calls, [("start", "lab-agent", "v1.1.0")])
        self.store.set_action(OPERATOR, state.revision, "package.update", forbidden=True)
        self.assertIn("operation forbidden", update()["content"][0]["text"])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(update(parameters={"agent_id":"other-agent","version":"v1.1.0"})["isError"])
        self.assertEqual(len(self.calls), 1)
        # Find the registered status tool to avoid relying on an invented name.
        status_binding = next(b for b in server.operation_bindings.values()
                              if b.id == "host-agent.update_status")
        read = invoke("host-agent.update_status", status_binding.tool,
                      {"agent_id":"lab-agent","job_id":self.job})
        self.assertFalse(read["isError"])
        self.assertEqual(self.calls[-1], ("status","lab-agent",self.job))

    def test_structured_and_shell_dispatch_enforce_independent_actions(self):
        def record(args):
            self.calls.append(args)
            return "{}"
        power = replace(REGISTRY["proxmox_guest_power"], handler=record)
        shell = Tool("docker_exec_container", "Execute in a container", {}, record,
                     read_only=False, validate_arguments=lambda args: args == {"argv": ["restart"]})
        self.registry = {power.name: power, shell.name: shell}
        guard = InvocationPolicy(self.adapter, CLIENT,
            lambda binding, params: ResolvedOperation(Scope.CONNECTED_SYSTEM, "fixture"))
        server, invoke = self.mcp(guard)
        power_binding = next(b for b in server.operation_bindings.values() if b.id == "proxmox.proxmox_guest_power")
        shell_binding = next(b for b in server.operation_bindings.values() if b.id == "docker.docker_exec_container")
        params = {"node": "fixture", "kind": "vm", "vmid": 100, "action": "start"}
        def start():
            return invoke(power_binding.id, power_binding.tool, params)
        def execute():
            return invoke(shell_binding.id, shell_binding.tool, {"argv": ["restart"]})
        self.assertIn("approval required", start()["content"][0]["text"])
        self.assertIn("approval required", execute()["content"][0]["text"])
        state = self.store.set_action(OPERATOR, 0, "guest.start", ask=False)
        self.assertFalse(start()["isError"])
        self.assertIn("approval required", execute()["content"][0]["text"])
        state = self.store.set_action(OPERATOR, state.revision, "guest.start", forbidden=True)
        self.assertIn("operation forbidden", start()["content"][0]["text"])
        state = self.store.set_action(OPERATOR, state.revision, "shell.command", ask=False)
        self.assertFalse(execute()["isError"])
        self.store.set_action(OPERATOR, state.revision, "shell.command", forbidden=True)
        self.assertIn("operation forbidden", execute()["content"][0]["text"])
        self.assertEqual(len(self.calls), 2)

    def test_legacy_path_unchanged_without_context(self):
        server, invoke = self.mcp()
        b = next(b for b in server.operation_bindings.values() if b.id == "host-agent.update")
        self.assertFalse(invoke(tool=b.tool)["isError"])
        self.assertEqual(self.resolved, [])

    def test_web_explicit_click_and_same_forbidden_state(self):
        token = Path(self.temp.name) / "credential"
        token.write_text("test-operator-key")
        operator = OperatorAuth(token)
        path = "/operator/host-agents/update"
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                         agent_updates=self.actions, invocation_policy=self.guard(OPERATOR)) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def post(fields, authorized=True):
                    headers = {"Content-Type": "application/x-www-form-urlencoded"}
                    if authorized:
                        headers["Authorization"] = "Bearer test-operator-key"
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        conn.request("POST", path, body=urlencode(fields), headers=headers)
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                fields = {"csrf":operator.csrf,"agent_id":"lab-agent","version":"v1.1.0"}
                self.assertEqual(post(fields, False)[0], 401)
                self.assertEqual(post(dict(fields, csrf="bad"))[0], 403)
                self.assertEqual(self.resolved, [])
                self.assertEqual(post(fields)[0], 200)
                self.assertEqual(self.calls, [("start","lab-agent","v1.1.0")])
                self.store.set_action(OPERATOR,0,"package.update",forbidden=True)
                self.assertEqual(post(fields)[0], 403)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(post({"csrf":operator.csrf,"agent_id":"lab-agent","job_id":self.job})[0], 200)
                self.assertEqual(self.calls[-1], ("status","lab-agent",self.job))
                self.assertEqual(self.resolved[0][0], "host-agent.update")
                self.assertEqual(self.resolved[-1][0], "host-agent.update_status")
            finally:
                server.shutdown()
                thread.join(3)


if __name__ == "__main__":
    unittest.main()
