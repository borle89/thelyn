"""Isolated real HTTPS release listing, native Agent, and normal Gateway catalogue."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from homelab_commander.agent_artifacts import cache_from_env
from homelab_commander.agent_overview import AgentOverview
from homelab_commander.host_client import AgentRegistry, _gateway_call, serve_agent_gateway


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ("aiohttp", "cryptography")),
                     "agent-link dependencies required")
@unittest.skipUnless(os.environ.get("ROOTINE_TEST_AGENT_BINARY"), "a built native Go agent is needed")
@unittest.skipUnless(shutil.which("openssl"), "TLS fixture needs openssl")
class NativeReleaseAndProfileIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_authenticated_catalog_and_manual_hourly_native_profile_refresh(self):
        from aiohttp import web

        binary = os.environ["ROOTINE_TEST_AGENT_BINARY"]
        installed = subprocess.check_output([binary, "--version"], text=True).strip()
        match = re.match(r"^v(\d+)\.(\d+)\.(\d+)", installed)
        self.assertIsNotNone(match)
        major, minor, patch_number = map(int, match.groups())
        newer = f"v{major}.{minor}.{patch_number + 1}"
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine().lower()]
        clock = [time.time()]

        with tempfile.TemporaryDirectory(prefix="native-source-fixture-") as work:
            folder = Path(work)
            cert, key = folder / "cert.pem", folder / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            credential = "synthetic-release-read-token"
            token_file = folder / "credential"
            token_file.write_text(credential)
            token_file.chmod(0o600)
            mapping = folder / "credentials.json"
            mapping.write_text(json.dumps({"credentials": {"fixture-release-read": str(token_file)}}))
            mapping.chmod(0o600)
            versions = [installed]
            authenticated = []

            async def catalogue(request):
                if request.headers.get("Authorization") != "token " + credential:
                    return web.Response(status=401)
                if request.query.get("limit") != "50" or request.query.get("page") != "1":
                    return web.Response(status=400)
                authenticated.append(1)
                return web.json_response([
                    {"tag_name": "host-agent-" + version, "draft": False, "prerelease": "-" in version,
                     "assets": [{"name": "manifest.json", "size": 1}, {"name": "SHA256SUMS", "size": 1},
                                {"name": f"rootine-host-agent-linux-{arch}", "size": 1}]}
                    for version in versions])
            app = web.Application()
            app.router.add_get("/api/v1/repos/fixture/repository/releases", catalogue)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
            await site.start()
            source_port = runner.addresses[0][1]
            gateway_state = folder / "gateway"
            gateway_state.mkdir(mode=0o700)
            socket_path = gateway_state / "gateway.sock"
            registry = AgentRegistry(gateway_state / "agents.sqlite3", clock=lambda: clock[0])
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                gateway_port = sock.getsockname()[1]
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "SSL_CERT_FILE": str(cert), "HOMELAB_COMMANDER_GITEA_URL": f"https://127.0.0.1:{source_port}",
                   "HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF": "fixture-release-read",
                   "HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(mapping),
                   "HOMELAB_COMMANDER_AGENT_RELEASE_REPOSITORY": "fixture/repository",
                   "HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN": "https://gateway.fixture.invalid",
                   "HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": str(socket_path),
                   "HOMELAB_COMMANDER_RELEASE_PREVIEW": "1"}
            views = []
            def timed_overview(*args, **kwargs):
                view = AgentOverview(*args, **kwargs, clock=lambda: clock[0])
                views.append(view)
                return view

            agent = None
            task = None
            try:
                with patch.dict(os.environ, env, clear=True), patch("homelab_commander.agent_overview.AgentOverview", side_effect=timed_overview):
                    cache = cache_from_env(env, state_dir=gateway_state)
                    self.assertEqual(cache.directory, gateway_state / "release-cache")
                    self.assertEqual(cache.refs, {})
                    task = asyncio.create_task(serve_agent_gateway(
                        registry, bind="127.0.0.1", port=gateway_port, tls=None,
                        socket_path=socket_path, artifact_cache=cache))
                    for _ in range(120):
                        if socket_path.exists() and views and views[0].release_status == "fresh":
                            break
                        await asyncio.sleep(.05)
                    self.assertTrue(socket_path.exists())
                    self.assertEqual(views[0].release_status, "fresh")
                    self.assertEqual(len(authenticated), 1)
                    state = folder / "native-identity.json"
                    enroll = await asyncio.create_subprocess_exec(
                        binary, "enroll", "--state", str(state), "--server", f"http://127.0.0.1:{gateway_port}",
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                    try:
                        _, stderr = await asyncio.wait_for(enroll.communicate(registry.issue("fixture").encode()+b"\n"), 10)
                        self.assertEqual(enroll.returncode, 0, stderr.decode())
                    finally:
                        if enroll.returncode is None:
                            enroll.kill()
                            await enroll.wait()
                    agent = await asyncio.create_subprocess_exec(
                        binary, "connect", "--state", str(state), stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL)
                    for _ in range(100):
                        if registry.profiles.snapshot("fixture", current=True)["profile"] is not None:
                            break
                        self.assertIsNone(agent.returncode)
                        await asyncio.sleep(.05)
                    self.assertIsNotNone(registry.profiles.snapshot("fixture", current=True)["profile"])
                    async def call(operation):
                        return await asyncio.to_thread(_gateway_call, "overview", {"operation": operation}, environ=env)
                    observed = await call("agent_overview")
                    self.assertEqual(observed["release_status"], "fresh")
                    self.assertTrue(observed["updates_configured"])
                    self.assertEqual(observed["items"][0]["installed"], installed)
                    self.assertEqual(observed["items"][0]["available"], installed)
                    self.assertFalse(observed["items"][0]["newer"])

                    versions.append(newer)
                    manually = await call("agent_overview_refresh")
                    self.assertEqual(len(authenticated), 2)
                    self.assertTrue(manually["items"][0]["newer"])
                    self.assertEqual(manually["items"][0]["available"], newer)
                    # Use the same due-only method invoked by the hourly worker,
                    # without making this test wait an actual hour.
                    await views[0].refresh()
                    self.assertEqual(len(authenticated), 2)
                    clock[0] += 3600
                    self.assertEqual((await call("agent_overview"))["release_status"], "stale")
                    await views[0].refresh()
                    self.assertEqual(len(authenticated), 3)
                    self.assertEqual((await call("agent_overview"))["release_status"], "fresh")

                    before = (await call("agent_profiles"))["items"][0]["observed_at"]
                    manual = await call("agent_profiles_refresh")
                    self.assertEqual(manual["refresh"]["updated"], 1)
                    self.assertNotEqual(manual["items"][0]["observed_at"], before)
                    self.assertEqual(manual["items"][0]["profile_status"], "observed")
                    self.assertEqual((await views[0].refresh_profiles())["attempted"], 0)
                    clock[0] += 24 * 3600
                    self.assertEqual((await call("agent_profiles"))["items"][0]["profile_status"], "stale")
                    self.assertEqual((await views[0].refresh_profiles())["updated"], 1)
                    after = (await call("agent_profiles"))["items"][0]
                    self.assertEqual(after["profile_status"], "observed")
                    self.assertNotEqual(after["observed_at"], manual["items"][0]["observed_at"])
                    self.assertEqual((await views[0].refresh_profiles())["attempted"], 0)
            finally:
                if agent is not None and agent.returncode is None:
                    agent.kill()
                    await agent.wait()
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                registry.db.close()
                await runner.cleanup()
