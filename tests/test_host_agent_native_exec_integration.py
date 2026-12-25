"""Actual native agent, Gateway, and stdio MCP policy on isolated loopback."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

from homelab_commander import host_client
from homelab_commander.policy_startup import CE_OPERATOR, PolicyRuntime


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ("aiohttp", "cryptography")),
                     "agent-link dependencies required")
@unittest.skipUnless(os.environ.get("ROOTINE_TEST_AGENT_BINARY"), "a built native Go agent is needed")
class NativeHostExecIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_native_exec_mcp_pipeline_central_decisions_and_exit_states(self):
        with tempfile.TemporaryDirectory(prefix="native-exec-fixture-") as work:
            folder = Path(work)
            socket_path = folder / "gateway.sock"
            registry = host_client.AgentRegistry(folder / "agents.sqlite3")
            policy = PolicyRuntime(folder / "policy")
            (folder / "audit.jsonl").touch(mode=0o600)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            task = asyncio.create_task(host_client.serve_agent_gateway(
                registry, bind="127.0.0.1", port=port, tls=None, socket_path=socket_path))
            agent = None
            mcp = None
            try:
                for _ in range(100):
                    try:
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                        if socket_path.exists():
                            break
                    except OSError:
                        pass
                    await asyncio.sleep(.05)
                self.assertTrue(socket_path.exists(), "gateway socket did not become available")
                binary = os.environ["ROOTINE_TEST_AGENT_BINARY"]
                state = folder / "identity.json"
                env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "PYTHONPATH": os.environ.get("PYTHONPATH", str(Path.cwd() / "src")),
                       "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(socket_path),
                       "HOMELAB_COMMANDER_POLICY_STATE_DIR": str(folder / "policy"),
                       "HOMELAB_COMMANDER_AUDIT_FILE": str(folder / "audit.jsonl")}
                # No SSH targets, keys or configuration are supplied to this MCP.
                enroll = await asyncio.create_subprocess_exec(
                    binary, "enroll", "--state", str(state), "--server", f"http://127.0.0.1:{port}",
                    env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE)
                try:
                    _, stderr = await asyncio.wait_for(enroll.communicate(registry.issue("fixture").encode()+b"\n"), 10)
                    self.assertEqual(enroll.returncode, 0, stderr.decode())
                finally:
                    if enroll.returncode is None:
                        enroll.kill()
                        await enroll.wait()
                agent = await asyncio.create_subprocess_exec(
                    binary, "connect", "--state", str(state), env=env,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                for _ in range(100):
                    rows = await asyncio.to_thread(host_client._agent_roster, env)
                    if rows.get("fixture") == "connected":
                        break
                    self.assertIsNone(agent.returncode)
                    await asyncio.sleep(.05)
                self.assertEqual(rows.get("fixture"), "connected")

                mcp = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "homelab_commander.server", env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
                serial = 0

                async def rpc(method, params=None, *, notification=False):
                    nonlocal serial
                    msg = {"jsonrpc": "2.0", "method": method}
                    if params is not None:
                        msg["params"] = params
                    if not notification:
                        serial += 1
                        msg["id"] = serial
                    mcp.stdin.write(json.dumps(msg).encode()+b"\n")
                    await mcp.stdin.drain()
                    if notification:
                        return None
                    line = await asyncio.wait_for(mcp.stdout.readline(), 15)
                    if not line:
                        self.fail("MCP process exited before response")
                    reply = json.loads(line)
                    self.assertEqual(reply["id"], serial)
                    self.assertNotIn("error", reply)
                    return reply["result"]

                await rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "native-fixture", "version": "1"}})
                await rpc("notifications/initialized", notification=True)
                self.assertEqual({tool["name"] for tool in (await rpc("tools/list"))["tools"]},
                                 {"operation_discover", "operation_query", "operation_execute",
                                  "operation_job", "operation_transfer", "operation_configure"})
                target = "agent.fixture"
                async def invoke(name, operation, parameters):
                    return await rpc("tools/call", {"name": name, "arguments": {
                        "operation": operation, "parameters": parameters}})
                async def execute(**parameters):
                    return await invoke("operation_execute", "host-agent.host_exec", {"target": target, **parameters})

                discovery = await rpc("tools/call", {"name": "operation_discover", "arguments": {
                    "operation": "host-agent.host_exec"}})
                row = json.loads(discovery["content"][0]["text"])["operations"][0]
                self.assertEqual(row["targets"], [target])
                self.assertEqual(row["target_details"][0]["transport"], "outbound-agent")
                self.assertFalse(row["read_only"])
                health = await invoke("operation_query", "host-agent.health", {"target": target})
                self.assertFalse(health["isError"], health)
                marker = folder / "blocked"
                denied = await execute(shell="printf blocked > blocked", cwd=str(folder))
                self.assertTrue(denied["isError"])
                self.assertIn("approval required", denied["content"][0]["text"])
                self.assertFalse(marker.exists())
                revision = policy.store.snapshot().revision
                state = policy.store.set_action(CE_OPERATOR, revision, "shell.command", forbidden=True)
                denied = await execute(shell="printf blocked > blocked", cwd=str(folder))
                self.assertTrue(denied["isError"])
                self.assertIn("operation forbidden", denied["content"][0]["text"])
                self.assertFalse(marker.exists())

                policy.store.set_action(CE_OPERATOR, state.revision, "shell.command", ask=False, forbidden=False)
                response = await execute(argv=["/bin/echo", "literal; $HOME"])
                self.assertFalse(response["isError"], response)
                result = json.loads(response["content"][0]["text"])
                self.assertEqual(result["transport"], "outbound-agent")
                self.assertEqual(result["stdout"], "literal; $HOME\n")
                self.assertEqual(result["exit_code"], 0)

                response = await execute(shell="printf '%s' \"$FIXTURE_EXEC\" | tr a-z A-Z; printf 'separate' >&2; pwd; exit 7",
                                         cwd=str(folder), env={"FIXTURE_EXEC": "fixture-value"})
                self.assertFalse(response["isError"], response)
                result = json.loads(response["content"][0]["text"])
                self.assertEqual((result["status"], result["exit_code"], result["stderr"]), ("exited", 7, "separate"))
                self.assertTrue(result["stdout"].startswith("FIXTURE-VALUE"))
                self.assertIn(str(folder), result["stdout"])
                self.assertFalse(result["stdout_truncated"])
                self.assertFalse(result["stderr_truncated"])
                self.assertFalse(marker.exists())

                response = await execute(shell="sleep 10 & wait", timeout_seconds=1)
                self.assertFalse(response["isError"], response)
                result = json.loads(response["content"][0]["text"])
                self.assertEqual(result["status"], "timed_out")
                self.assertIsNone(result["exit_code"])

                response = await execute(argv=[str(folder / "not-installed")])
                self.assertFalse(response["isError"], response)
                result = json.loads(response["content"][0]["text"])
                self.assertEqual(result["status"], "start_failed")
                self.assertIsNone(result["exit_code"])

                # Existing structured read remains functional with the same target.
                health = await invoke("operation_query", "host-agent.health", {"target": target})
                self.assertFalse(health["isError"], health)
                harmless = folder / "typed-read"
                harmless.write_text("structured fixture")
                structured = await invoke("operation_transfer", "host-agent.file_read", {"target": target, "path": str(harmless)})
                self.assertFalse(structured["isError"], "native structured operation no longer routes")

                agent.terminate()
                await asyncio.wait_for(agent.wait(), 5)
                for _ in range(100):
                    rows = await asyncio.to_thread(host_client._agent_roster, env)
                    if rows.get("fixture") == "offline":
                        break
                    await asyncio.sleep(.05)
                offline = await execute(argv=["/bin/echo", "not executed"])
                self.assertTrue(offline["isError"])
                self.assertIn("Agent not connected", offline["content"][0]["text"])
                audit = (folder / "audit.jsonl").read_text()
                self.assertIn("authorized", audit)
                self.assertIn("denied", audit)
                self.assertNotIn("fixture-value", audit)
                self.assertNotIn("printf", audit)
            finally:
                if mcp is not None and mcp.returncode is None:
                    mcp.stdin.close()
                    try:
                        await asyncio.wait_for(mcp.wait(), 5)
                    except TimeoutError:
                        mcp.kill()
                        await mcp.wait()
                if agent is not None and agent.returncode is None:
                    agent.kill()
                    await agent.wait()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                registry.db.close()
