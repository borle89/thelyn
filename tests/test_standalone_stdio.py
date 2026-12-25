"""Local Commander launch and compatibility with previously configured deployments."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from homelab_commander.server import Server
from homelab_commander.tools import Tool


def request(n, method, params=None):
    value = {"jsonrpc": "2.0", "method": method}
    if n is not None:
        value["id"] = n
    if params is not None:
        value["params"] = params
    return value


MESSAGES = [
    request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "local-test", "version": "1"}}),
    request(None, "notifications/initialized"),
    request(2, "tools/list"),
    request(3, "tools/call", {"name": "operation_query", "arguments": {
        "operation": "core.commander_info", "parameters": {}}}),
    request(4, "tools/call", {"name": "operation_query", "arguments": {
        "operation": "proxmox.proxmox_list_guests", "parameters": {"kind": "bad"}}}),
    request(5, "tools/call", {"name": "unknown"}),
    request(6, "tools/call", {"name": "operation_discover"}),
    request(7, "tools/call", {"name": "operation_query", "arguments": {
        "operation": "diagnosis.commander", "parameters": {"target": "local"}}}),
]


PUBLIC = {"operation_discover", "operation_query", "operation_execute",
          "operation_job", "operation_transfer", "operation_configure"}


def operations(result):
    return json.loads(result["content"][0]["text"])["operations"]


class StandaloneTest(unittest.TestCase):
    def launch(self, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        env.update(extra or {})
        with tempfile.TemporaryDirectory() as work:
            return subprocess.run(
                [sys.executable, "-B", "-m", "homelab_commander.server"], cwd=work, env=env,
                text=True, input="".join(json.dumps(msg) + "\n" for msg in MESSAGES),
                capture_output=True, timeout=10,
            )

    def test_plain_launch_without_policy_or_approvals(self):
        run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        replies = {row["id"]: row for row in map(json.loads, run.stdout.splitlines())}
        tools = replies[2]["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, PUBLIC)
        self.assertEqual({tool["name"] for tool in tools if tool["annotations"]["readOnlyHint"]},
                         {"operation_discover", "operation_query"})
        self.assertEqual({item["id"] for item in operations(replies[6]["result"])},
                         {"core.commander_info", "core.commander_error_lookup", "core.commander_owned_files", "diagnosis.commander",
                          "release-check.status", "release-check.refresh"})
        self.assertFalse(replies[7]["result"]["isError"])
        report = json.loads(replies[7]["result"]["content"][0]["text"])
        self.assertEqual(report["system"], "commander")
        self.assertEqual(report["checks"][0]["stage"], "mcp")
        self.assertTrue(report["checks"][0]["reachable"])
        self.assertFalse(replies[3]["result"]["isError"])
        self.assertEqual(replies[4]["result"]["content"][0]["text"], "tool not available")
        self.assertEqual(replies[5]["result"]["content"][0]["text"], "tool not available")
        events = list(map(json.loads, run.stderr.splitlines()))
        self.assertEqual(events[0]["outcome"], "start")
        self.assertEqual(events[-1]["outcome"], "stop")

    def test_legacy_config_does_not_fall_back(self):
        run = self.launch({"HOMELAB_COMMANDER_POLICY": "/nonexistent/commander.json",
                           "HOMELAB_COMMANDER_AUDIT_STDERR": "1"})
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")

    def test_existing_identity_without_policy_does_not_gain_tools(self):
        run = self.launch({"HOMELAB_COMMANDER_IDENTITY": "old-client", "HOMELAB_COMMANDER_AUDIT_STDERR": "1"})
        self.assertEqual(run.returncode, 0, run.stderr)
        replies = {row["id"]: row for row in map(json.loads, run.stdout.splitlines())}
        self.assertEqual({tool["name"] for tool in replies[2]["result"]["tools"]}, PUBLIC)
        self.assertEqual(operations(replies[6]["result"]), [])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertTrue(replies[7]["result"]["isError"])

    def test_future_registry_entries_are_not_exposed_implicitly(self):
        def forbidden(_):
            self.fail("unexpectedly called future handler")
        from io import StringIO
        for name, read_only in (("future", True), ("commander_info", False)):
            tool = Tool(name=name, description="", input_schema={}, handler=forbidden, read_only=read_only)
            server = Server(policy=None, registry={name: tool}, audit=StringIO())
            server.handle(MESSAGES[0])
            server.handle(MESSAGES[1])
            self.assertEqual({tool["name"] for tool in server.handle(MESSAGES[2])["result"]["tools"]}, PUBLIC)
            self.assertEqual(operations(server.handle(MESSAGES[6])["result"]), [])
            route = "operation_query" if read_only else "operation_execute"
            reply = server.handle(request(3, "tools/call", {"name": route, "arguments": {
                "operation": "core." + name, "parameters": {}}}))
            self.assertTrue(reply["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
