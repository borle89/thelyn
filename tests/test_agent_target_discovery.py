"""Automatically paired target aliases use the existing six-tool entry point."""
import asyncio
import importlib.util
import json
import os
import socket
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.api_tools import public_tools
from homelab_commander.server import Server, configured_registry


class AgentAliasesTest(unittest.TestCase):
    def test_explicit_alias_priority_and_collision_determinism(self):
        static = {"old-name": "paired", "agent.fresh": "other"}
        roster = {"fresh": "connected", "paired": "offline", "ssh": "connected"}
        links = host_client._agent_target_links(static, roster, {"agent.ssh"})
        self.assertEqual(links["old-name"], "paired")
        self.assertEqual(links["agent.fresh"], "other")
        self.assertEqual(links["agent.paired"], "paired")
        self.assertNotIn("agent.ssh", links)
        self.assertEqual(set(links.values()), {"paired", "other", "fresh", "ssh"})
        self.assertEqual(links, host_client._agent_target_links(static, dict(reversed(list(roster.items()))), {"agent.ssh"}))

    def test_registered_alias_does_not_fall_back_on_disconnection(self):
        with patch.dict(os.environ, {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/tmp/test-socket"}, clear=True):
            with patch.object(host_client, "_agent_roster", return_value={"fresh": "offline"}):
                with patch.object(host_client, "_gateway_call", side_effect=host_client.HostClientError("Agent not connected")):
                    with patch.object(host_client, "_call") as ssh:
                        with self.assertRaisesRegex(host_client.HostClientError, "Agent not connected"):
                            host_client.health("agent.fresh")
                        with self.assertRaisesRegex(host_client.HostClientError, "Unknown host target"):
                            host_client.health("fresh")
                        ssh.assert_not_called()

    def test_gateway_transport_unavailable_is_distinct(self):
        with tempfile.TemporaryDirectory() as work:
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(Path(work) / "missing.sock")}, clear=True):
                with patch.object(host_client, "_call") as ssh:
                    with self.assertRaisesRegex(host_client.HostClientError, "Agent gateway connection unavailable"):
                        host_client.health("agent.fresh")
                    ssh.assert_not_called()
                reg = configured_registry(os.environ)
                server = Server(None, "operator", registry=reg, audit=StringIO(),
                                local_tools=frozenset(reg), local_writes=frozenset({"api_write"}))
                response = server._call({"name": "operation_discover", "arguments": {"operation": "host-agent.health"}})
                self.assertFalse(response["isError"])
                found = json.loads(response["content"][0]["text"])["operations"][0]
                self.assertEqual(found["target_discovery"], "unavailable")
                self.assertEqual(found["targets"], [])


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ("aiohttp", "cryptography")),
                     "agent-link dependencies required")
class PairedTargetEntryPointTest(unittest.IsolatedAsyncioTestCase):
    async def test_pair_after_start_discover_route_disconnect(self):
        from aiohttp import ClientSession
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            socket_path = directory / "gateway.sock"
            registry = host_client.AgentRegistry(directory / "agents.sqlite3")
            self.addCleanup(registry.db.close)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            task = asyncio.create_task(host_client.serve_agent_gateway(
                registry, bind="127.0.0.1", port=port, tls=None, socket_path=socket_path))
            try:
                for _ in range(100):
                    if socket_path.exists():
                        break
                    await asyncio.sleep(.02)
                self.assertTrue(socket_path.exists())
                with patch.dict(os.environ, {
                    "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(socket_path),
                }, clear=True):
                    reg = configured_registry(os.environ)
                    server = Server(None, "operator", registry=reg, audit=StringIO(),
                                    local_tools=frozenset(reg), local_writes=frozenset({"api_write"}))
                    self.assertEqual(len(public_tools()), 6)

                    async def call(name, args):
                        return await asyncio.to_thread(server._call, {"name": name, "arguments": args})

                    async def discover():
                        response = await call("operation_discover", {"module": "host-agent"})
                        self.assertFalse(response["isError"])
                        return {row["id"]: row for row in json.loads(response["content"][0]["text"])["operations"]}

                    # Build the registry before pairing. No pending/unenrolled
                    # identity must be advertised as an actual target.
                    code = registry.issue("fresh")
                    self.assertNotIn("agent.fresh", (await discover())["host-agent.health"].get("targets", []))
                    key = Ed25519PrivateKey.generate()
                    async with ClientSession() as session:
                        async with session.post(f"http://127.0.0.1:{port}/agent/enroll", json={
                            "code": code, "public_key": host_client._encode_link(key.public_key().public_bytes_raw()),
                        }) as enrollment:
                            self.assertEqual(enrollment.status, 201)
                            identity = (await enrollment.json())["agent_id"]
                        self.assertEqual(identity, "fresh")
                        self.assertEqual((await discover())["host-agent.health"]["target_details"],
                                         [{"target": "agent.fresh", "agent_id": "fresh",
                                           "transport": "outbound-agent", "connection": "offline"}])

                        async with session.ws_connect(f"http://127.0.0.1:{port}/agent/connect") as ws:
                            challenge = await ws.receive_json()
                            nonce = host_client._decode_link(challenge["nonce"], 32)
                            signature = key.sign(b"commander-agent-wss-v1\x00" + nonce)
                            await ws.send_json({"type": "authenticate", "agent_id": identity,
                                                "signature": host_client._encode_link(signature)})
                            self.assertEqual((await ws.receive_json())["type"], "ready")
                            response = await discover()
                            self.assertEqual(response["host-agent.health"]["target_details"][0]["connection"],
                                             "connected")
                            self.assertIn("agent.fresh", response["host-agent.file_read"]["targets"])
                            self.assertIn("agent.fresh", response["host-agent.observation_start"]["targets"])
                            for name in ("package_check", "package_candidates", "package_job", "package_job_status"):
                                self.assertEqual(response["host-agent."+name]["targets"], ["agent.fresh"])
                                self.assertEqual(response["host-agent."+name]["target_details"][0]["transport"], "outbound-agent")
                            self.assertEqual(await asyncio.to_thread(host_client.outbound_target_for_identity, identity),
                                             "agent.fresh")

                            async def reply_once():
                                request = await ws.receive_json()
                                self.assertEqual(request["operation"], "health")
                                await ws.send_json({"type": "result", "id": request["id"],
                                                    "result": {"status": "ok", "protocol": 1}})
                            responder = asyncio.create_task(reply_once())
                            result = await call("operation_query", {
                                "operation": "host-agent.health", "parameters": {"target": "agent.fresh"}})
                            await asyncio.wait_for(responder, 5)
                            self.assertFalse(result["isError"], result)
                            self.assertEqual(json.loads(result["content"][0]["text"]),
                                             {"target": "agent.fresh", "status": "ok", "protocol": 1})

                            async def reply_diagnosis():
                                for operation in ("health", "service_status"):
                                    request = await ws.receive_json()
                                    self.assertEqual(request["operation"], operation)
                                    data = ({"status": "ok", "protocol": 1} if operation == "health" else
                                            {"unit": "dbus.service", "ActiveState": "active",
                                             "LoadState": "loaded", "SubState": "running"})
                                    await ws.send_json({"type": "result", "id": request["id"], "result": data})
                            found = await call("operation_discover", {"operation": "diagnosis.linux_service"})
                            self.assertIn("agent.fresh", json.loads(found["content"][0]["text"])["operations"][0]["targets"])
                            responder = asyncio.create_task(reply_diagnosis())
                            diagnosis = await call("operation_query", {
                                "operation": "diagnosis.linux_service",
                                "parameters": {"target": "agent.fresh", "unit": "dbus.service"}})
                            await asyncio.wait_for(responder, 5)
                            self.assertFalse(diagnosis["isError"], diagnosis)
                            report = json.loads(diagnosis["content"][0]["text"])
                            self.assertEqual(report["checks"][0]["stage"], "outbound-agent")
                            self.assertEqual(report["checks"][0]["status"], "works")
                            self.assertEqual(report["checks"][1]["status"], "works")

                    await asyncio.sleep(.05)
                    offline = await call("operation_query", {
                        "operation": "host-agent.health", "parameters": {"target": "agent.fresh"}})
                    self.assertTrue(offline["isError"])
                    self.assertIn("Agent not connected", offline["content"][0]["text"])
                    unknown = await call("operation_query", {
                        "operation": "host-agent.health", "parameters": {"target": "fresh"}})
                    self.assertTrue(unknown["isError"])
                    self.assertIn("Unknown host target", unknown["content"][0]["text"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
