"""Typed fixed host errors and real local gateway boundary fixtures."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.api_tools import api_tools
from homelab_commander.host_error_catalog import classify_host_error
from homelab_commander.server import Server
from homelab_commander.tools import Tool


@contextmanager
def local_gateway(path, reply):
    """Actual Unix socket with a disposable gateway protocol peer, no host action."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(3)
        requests = []
        errors = []

        def run():
            try:
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    with conn.makefile("rb") as source:
                        requests.append(json.loads(source.readline(100000)))
                    if reply is not None:
                        conn.sendall(json.dumps(reply).encode() + b"\n")
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        yield requests
        thread.join(4)
        if thread.is_alive() or errors:
            raise AssertionError("Gateway test peer failed or exceeded its deadline")


class HostCatalogueTest(unittest.TestCase):
    def test_existing_error_names_keep_exact_classification(self):
        for old in ("Host is not configured in Commander", "Managed SSH host is not configured in Commander"):
            self.assertEqual(classify_host_error(old), classify_host_error(old.replace("Commander", "Thelyn")))
            self.assertEqual(classify_host_error(old)[0], "-t/CORE/004")

    def make_server(self):
        registry = {tool.name: tool for tool in api_tools(
            Tool, {"host-agent": host_client.host_agent_api_operations()})}
        log = io.StringIO()
        server = Server(policy=None, registry=registry, audit=log, local_tools=frozenset(registry))
        server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "fixture", "version": "1"}}})
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return server, log

    def request(self, server, target, operation="health", **params):
        return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "operation_query", "arguments": {
                                  "operation": "host-agent." + operation,
                                  "parameters": {"target": target, **params}}}})["result"]

    def assert_error(self, result, code, reason, outcome):
        self.assertTrue(result["isError"])
        metadata = result["structuredContent"]["error"]
        self.assertEqual(metadata["code"], code)
        self.assertEqual(metadata["details"]["reason"], reason)
        self.assertEqual(metadata["details"].get("action_outcome"), outcome)
        return metadata["details"]

    def test_bad_target_versus_invalid_schema(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(host_client, "_managed_profiles", return_value={}):
            server, log = self.make_server()
            with patch.object(host_client, "_exchange") as ssh:
                unknown = self.request(server, "secret-like-unknown-target")
                invalid = self.request(server, "secret-like-unknown-target", "service_status", unit="not-an-unit")
            expected = ("Unknown host target; use operation_discover to find a configured target"
                        if hasattr(host_client, "_resolve_outbound") else "Host is not configured in Thelyn")
            self.assertEqual(unknown["content"][0]["text"], expected)
            self.assertEqual(self.assert_error(unknown, "-t/CORE/004", "unknown_target", "not_dispatched")
                             ["discovery_tool"], "operation_discover")
            self.assertEqual(invalid["content"][0]["text"], "unexpected arguments")
            self.assert_error(invalid, "-t/CORE/004", "invalid_parameters", "not_dispatched")
            ssh.assert_not_called()
            self.assertNotIn("secret-like-unknown-target", json.dumps([unknown, invalid]) + log.getvalue())

    def test_gateway_fixture_distinguishes_offline_from_unknown_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            links = Path(tmp) / "links.json"
            links.write_text(json.dumps({"host": "private-agent-id"}))
            for idx, (reply, code, reason, outcome, legacy) in enumerate((
                ({"error": "Agent not connected"}, "-t/AGT/001", "agent_not_connected", "not_dispatched", "Agent not connected"),
                ({"error": "Agent disconnected; result unknown"}, "-t/CON/006", "result_unknown", "unknown", "Agent result unknown; do not retry automatically"),
                (None, "-t/CON/006",
                 "result_unknown" if hasattr(host_client, "_resolve_outbound") else "response_unconfirmed",
                 "unknown",
                 "Agent gateway response unknown; do not retry automatically"
                 if hasattr(host_client, "_resolve_outbound") else "Host-agent response not confirmed"),
            )):
                path = Path(tmp) / f"gateway{idx}.sock"
                with local_gateway(path, reply) as captured, patch.dict(os.environ, {
                    "HOMELAB_COMMANDER_AGENT_LINKS": str(links),
                    "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(path),
                }, clear=True):
                    server, log = self.make_server()
                    result = self.request(server, "host")
                    self.assertEqual(result["content"][0]["text"], legacy)
                    metadata = self.assert_error(result, code, reason, outcome)
                    self.assertEqual(metadata["recommended_action"],
                                     "check_agent_connection" if idx == 0 else "inspect_before_retry")
                    self.assertNotIn("private-agent-id", json.dumps(result) + log.getvalue())
                    self.assertIn(reason, log.getvalue())
                self.assertEqual(captured, [{"agent_id": "private-agent-id", "request": {"operation": "health"}}])

    def test_gateway_not_configured_distinct_from_agent_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            links = Path(tmp) / "links.json"
            links.write_text(json.dumps({"host": "private-agent-id"}))
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_AGENT_LINKS": str(links)}, clear=True):
                server, _ = self.make_server()
                details = self.assert_error(self.request(server, "host"), "-t/CORE/003",
                                            "gateway_not_configured", "not_dispatched")
                self.assertEqual(details["recommended_action"], "check_gateway_configuration")

    @unittest.skipUnless(hasattr(host_client, "_resolve_outbound"), "requires automatic agent target discovery")
    def test_auto_target_lookup_wrong_alias_and_gateway_connection_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gateway.sock"
            reply = {"result": {"agents": [{"agent_id": "private-agent-id", "connection": "connected"}]}}
            with local_gateway(path, reply) as captured, patch.dict(os.environ, {
                "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(path),
            }, clear=True):
                server, log = self.make_server()
                with patch.object(host_client, "_exchange") as ssh:
                    unknown = self.request(server, "wrong-alias")
                self.assert_error(unknown, "-t/CORE/004", "unknown_target", "not_dispatched")
                ssh.assert_not_called()
                self.assertNotIn("private-agent-id", json.dumps(unknown) + log.getvalue())
            self.assertEqual(captured, [{"agent_id": "overview", "request": {"operation": "agent_targets"}}])
            with patch.dict(os.environ, {
                "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(Path(tmp) / "missing.sock"),
            }, clear=True):
                server, _ = self.make_server()
                result = self.request(server, "agent.private-agent-id")
                self.assert_error(result, "-t/CORE/003", "gateway_unavailable", "not_dispatched")

    def test_automatic_target_alias_contract_and_unclassified_fallback(self):
        examples = (
            ("Unknown host target; use operation_discover to find a configured target", "-t/CORE/004", "unknown_target"),
            ("Invalid host target; use operation_discover", "-t/CORE/004", "invalid_target"),
            ("This operation requires an outbound host agent; use operation_discover", "-t/CORE/004", "target_transport_mismatch"),
            ("Agent gateway connection unavailable", "-t/CORE/003", "gateway_unavailable"),
            ("Agent gateway response unknown; do not retry automatically", "-t/CON/006", "result_unknown"),
            ("Agent target discovery response not confirmed", "-t/CORE/999", "discovery_unconfirmed"),
            ("No callable outbound target; use target discovery", "-t/CORE/004", "unknown_target"),
            ("Native outbound agent is required", "-t/CORE/004", "target_transport_mismatch"),
            ("Installed agent does not support native package jobs", "-t/AGT/003", "package_worker_unavailable"),
            ("Native package worker is unavailable", "-t/AGT/003", "package_worker_unavailable"),
            ("Host package job acceptance unknown", "-t/CON/006", "package_job_unconfirmed"),
            ("Host package job status unavailable", "-t/CON/006", "package_job_unconfirmed"),
            ("Agent not connected: private-token-example", "-t/CORE/999", "unclassified_host_failure"),
        )
        for message, code, reason in examples:
            resolved, details = classify_host_error(message)
            self.assertEqual(resolved, code)
            self.assertEqual(details["reason"], reason)
            self.assertNotIn("private-token-example", json.dumps(details))
