import unittest
import importlib.util
from unittest.mock import AsyncMock
if importlib.util.find_spec("cryptography"):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
from homelab_commander.host_client import AgentRegistry, _encode_link
from homelab_commander.agent_uninstall import _DOMAIN


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "agent-link dependencies required")
class AgentUninstallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registry = AgentRegistry(":memory:")
        self.key = Ed25519PrivateKey.generate()
        raw = self.key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        self.registry.enroll(self.registry.issue("fixture"), _encode_link(raw))
        self.gateway = type("Gateway",(),{"sessions": {}, "request":AsyncMock()})()

    def receipt(self, job, status, key=None):
        data = _DOMAIN+b"fixture\x00"+job["job_id"].encode()+b"\x00"+status.encode()
        return {"agent_id":"fixture","uninstall_job":job["job_id"],"status":status,
                "signature":_encode_link((key or self.key).sign(data))}

    async def test_offline_never_means_removed(self):
        job = await self.registry.uninstalls.start(self.gateway,"fixture")
        self.assertEqual(job["status"],"pending")
        self.assertEqual(job["reason"],"agent_offline")
        self.assertIn(job["job_id"],job["local_command"])
        again=await self.registry.uninstalls.start(self.gateway,"fixture")
        self.assertEqual(job,again)
        self.assertEqual(self.registry.uninstalls.removed(),set())
        with self.assertRaises(ValueError):
            self.registry.uninstalls.receipt(self.receipt(job,"completed",Ed25519PrivateKey.generate()))
        self.assertEqual(self.registry.uninstalls.get("fixture",job["job_id"])["status"],"pending")
        fail=self.registry.uninstalls.receipt(self.receipt(job,"failed"))
        self.assertEqual(fail["status"],"failed")
        self.assertIsNotNone(self.registry.db.execute("SELECT 1 FROM agent WHERE agent_id='fixture'").fetchone())

    async def test_authenticated_receipt_removes_only_enrollment(self):
        self.gateway.sessions={"fixture":object()}
        job=await self.registry.uninstalls.start(self.gateway,"fixture")
        self.assertEqual(job["status"],"pending")
        self.gateway.request.assert_awaited_once_with("fixture",{"operation":"uninstall","job_id":job["job_id"]})
        receipt=self.receipt(job,"completed")
        completed=self.registry.uninstalls.receipt(receipt)
        self.assertEqual(completed["status"],"completed")
        self.assertEqual(self.registry.uninstalls.receipt(receipt),completed)
        self.assertEqual(self.registry.uninstalls.removed(),{"fixture"})
        self.assertIsNone(self.registry.db.execute("SELECT 1 FROM agent WHERE agent_id='fixture'").fetchone())
        self.assertEqual((await self.registry.uninstalls.start(self.gateway,"fixture"))["status"],"completed")

    async def test_old_updater_without_uninstall_never_retires_registration(self):
        from homelab_commander.host_client import HostClientError
        self.gateway.sessions={"fixture":object()}
        self.gateway.request.side_effect=HostClientError("Host operation did not succeed")
        job=await self.registry.uninstalls.start(self.gateway,"fixture")
        self.assertEqual(job["status"],"pending")
        self.assertEqual(job["reason"],"request_unconfirmed")
        self.assertIsNotNone(self.registry.db.execute("SELECT public_key FROM agent WHERE agent_id='fixture'").fetchone())
        self.assertEqual(self.registry.uninstalls.removed(),set())

    @unittest.skipUnless(importlib.util.find_spec("aiohttp"), "agent gateway dependencies required")
    async def test_real_receipt_http_route(self):
        from aiohttp.test_utils import TestClient,TestServer
        from homelab_commander.host_client import make_agent_app
        job=await self.registry.uninstalls.start(self.gateway,"fixture")
        client=TestClient(TestServer(make_agent_app(self.registry,self.gateway)))
        await client.start_server()
        try:
            async with client.post("/agent/enroll",json=self.receipt(job,"completed",Ed25519PrivateKey.generate())) as resp:
                self.assertEqual(resp.status,400)
            self.assertEqual(self.registry.uninstalls.get("fixture",job["job_id"])["status"],"pending")
            async with client.post("/agent/enroll",json=self.receipt(job,"completed")) as resp:
                self.assertEqual(resp.status,200)
                self.assertEqual(await resp.json(),{"status":"completed"})
            self.assertEqual(self.registry.uninstalls.removed(),{"fixture"})
        finally:
            await client.close()
