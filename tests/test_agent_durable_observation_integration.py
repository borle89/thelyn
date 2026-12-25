"""Opt-in real agent process fixture; requires disposable systemctl test double.

Set ROOTINE_TEST_OBSERVATION_STATE_FILE to the state file read by an externally
provided /usr/bin/systemctl fixture. This test never replaces systemctl itself.
Use only an isolated test container, never a real host.
"""
import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

from homelab_commander.host_client import AgentGateway, AgentRegistry, make_agent_app


@unittest.skipUnless(os.environ.get("ROOTINE_TEST_AGENT_BINARY")
                     and os.environ.get("ROOTINE_TEST_OBSERVATION_STATE_FILE")
                     and importlib.util.find_spec("aiohttp")
                     and importlib.util.find_spec("cryptography"),
                     "built agent and disposable systemctl state fixture required")
class DurableObservationIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_process_restart_while_offline(self):
        from aiohttp import web
        state_file = Path(os.environ["ROOTINE_TEST_OBSERVATION_STATE_FILE"])
        state_file.write_text("active")
        cmd = os.environ["ROOTINE_TEST_AGENT_BINARY"]
        registry = AgentRegistry(":memory:")
        gateway = AgentGateway(registry)
        runner = None
        agent = None
        watch_id = "d" * 32

        async def wait_for(read, timeout=15):
            async def loop():
                while True:
                    value = read()
                    if value:
                        return value
                    if agent is not None:
                        self.assertIsNone(agent.returncode)
                    await asyncio.sleep(.1)
            return await asyncio.wait_for(loop(), timeout)

        async def server(port=0):
            nonlocal runner
            runner = web.AppRunner(make_agent_app(registry, gateway))
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            return runner.addresses[0][1]

        try:
            with tempfile.TemporaryDirectory() as work:
                identity = str(Path(work) / "identity.json")
                spool = Path(identity + ".observations.json")

                def pending():
                    return json.loads(spool.read_text())["events"] if spool.exists() else []

                async def start_agent():
                    return await asyncio.create_subprocess_exec(cmd, "connect", "--state", identity,
                                                                 stdout=asyncio.subprocess.DEVNULL,
                                                                 stderr=asyncio.subprocess.DEVNULL)

                port = await server()
                enrollment = await asyncio.create_subprocess_exec(
                    cmd, "enroll", "--state", identity, "--server", f"http://127.0.0.1:{port}",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE)
                _, errors = await asyncio.wait_for(enrollment.communicate(registry.issue("fixture").encode()+b"\n"), 10)
                self.assertEqual(enrollment.returncode, 0, errors.decode())
                agent = await start_agent()
                await wait_for(lambda: gateway.sessions.get("fixture"))
                reply = await gateway.request("fixture", {"operation": "observation_start",
                    "watch_id": watch_id, "unit": "fixture.service", "duration_seconds": 28})
                deadline = datetime.fromisoformat(reply["expires_at"])
                await wait_for(lambda: registry.observations.list("fixture", watch_id, 10)["events"])
                await wait_for(lambda: spool.exists() and pending() == [])
                await gateway.sessions["fixture"][0].close()
                await runner.cleanup()
                runner = None
                state_file.write_text("failed")
                first = await wait_for(lambda: pending() if len(pending()) == 1 and pending()[0]["state"] == "failed" else None)
                agent.kill()
                await agent.wait()
                agent = await start_agent()
                await asyncio.sleep(6)
                self.assertEqual(pending(), first, "unchanged state duplicated after actual process restart")
                state_file.write_text("inactive")
                second = await wait_for(lambda: pending() if len(pending()) == 2 else None)
                self.assertEqual(second[0], first[0])
                self.assertEqual(second[1]["state"], "inactive")
                self.assertLess(datetime.fromisoformat(second[0]["observed_at"]), datetime.fromisoformat(second[1]["observed_at"]))
                await asyncio.sleep(max(0, (deadline-datetime.now(timezone.utc)).total_seconds()) + 2)
                state_file.write_text("active")
                await asyncio.sleep(6)
                self.assertEqual(pending(), second, "watch captured after original expiry")
                await server(port)
                await wait_for(lambda: gateway.sessions.get("fixture"), timeout=30)
                replay = await wait_for(lambda: registry.observations.list("fixture", watch_id, 10)["events"]
                                        if len(registry.observations.list("fixture", watch_id, 10)["events"]) == 3 else None)
                self.assertEqual(replay[:2], list(reversed(second)))
                self.assertEqual(replay[2]["state"], "active")
                self.assertEqual(len({event["id"] for event in replay}), 3)
                await wait_for(lambda: pending() == [])
        finally:
            if agent is not None and agent.returncode is None:
                agent.kill()
                await agent.wait()
            if runner is not None:
                await runner.cleanup()
