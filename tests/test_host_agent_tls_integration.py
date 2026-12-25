"""Loopback-only tests for outbound agent transports; no SSH or systemd."""
import asyncio
import importlib.util
import os
import platform
import shutil
import shlex
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path

from homelab_commander.host_client import (
    AgentGateway, AgentRegistry, _encode_link, make_agent_app, render_agent_install,
)


class AgentInstallTransportTest(unittest.TestCase):
    def test_installer_preserves_controller_scheme_but_artifact_uses_https(self):
        options = dict(
            bundle_url="https://packages.example.net/agent",
            updater_url="https://packages.example.net/updater", updater_digest="b" * 64,
            digest="a" * 64, user="operator", ca_pem=None, code=_encode_link(bytes(32)),
        )
        for scheme in ("http", "https"):
            server = f"{scheme}://rootine.example.net"
            with self.subTest(scheme=scheme):
                command = render_agent_install(server=server, **options)
                assignment = next(line for line in command.splitlines() if line.startswith("server="))
                self.assertEqual(shlex.split(assignment), [f"server={server}"])
        with self.assertRaises(ValueError):
            render_agent_install(server="http://rootine.example.net",
                                 **{**options, "bundle_url": "http://packages.example.net/agent"})


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("aiohttp", "cryptography", "websockets")),
    "the agent-link dependencies are needed",
)
@unittest.skipUnless(os.environ.get("ROOTINE_TEST_AGENT_BINARY"), "a built Go agent is needed")
class AgentTLSIntegrationTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the TLS fixture")
    async def test_https_enrollment_and_wss_reconnect(self):
        await self.check_transport(secure=True)

    async def test_http_enrollment_and_ws_reconnect(self):
        await self.check_transport(secure=False)

    async def check_transport(self, *, secure):
        from aiohttp import web

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            cert, key = folder / "cert.pem", folder / "key.pem"
            tls = None
            if secure:
                subprocess.run(
                    ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                     "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                     "-keyout", str(key), "-out", str(cert)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                )
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(cert, key)
            registry = AgentRegistry(":memory:")
            gateway = AgentGateway(registry)
            runner = web.AppRunner(make_agent_app(registry, gateway))
            await runner.setup()
            agent = None
            try:
                await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls).start()
                scheme = "https" if secure else "http"
                url = f"{scheme}://127.0.0.1:{runner.addresses[0][1]}"
                state = folder / "agent.json"
                cmd = (os.environ["ROOTINE_TEST_AGENT_BINARY"],)
                common = ("--state", str(state))
                if secure:
                    common += ("--ca-file", str(cert))
                enrollment = await asyncio.create_subprocess_exec(
                    *cmd, "enroll", *common, "--server", url,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    _, stderr = await asyncio.wait_for(
                        enrollment.communicate(registry.issue("lab-agent").encode() + b"\n"), 10)
                    self.assertEqual(enrollment.returncode, 0, stderr.decode())
                finally:
                    if enrollment.returncode is None:
                        enrollment.kill()
                        await enrollment.wait()

                agent = await asyncio.create_subprocess_exec(
                    *cmd, "connect", *common, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )

                async def wait_for_session(previous=None):
                    while True:
                        session = gateway.sessions.get("lab-agent")
                        if session is not None and session is not previous:
                            return session
                        self.assertIsNone(agent.returncode, "agent process exited")
                        await asyncio.sleep(0.05)

                first = await asyncio.wait_for(wait_for_session(), 10)
                version = subprocess.check_output([*cmd, "--version"], text=True).strip()
                arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine().lower()]
                expected = {"status": "ok", "protocol": 1, "version": version, "platform": f"linux/{arch}"}
                result = await asyncio.wait_for(
                    gateway.request("lab-agent", {"operation": "health"}), 5)
                self.assertEqual(result, expected)
                # The profile is collected without a separate operator action.
                profile = registry.profiles.snapshot("lab-agent", current=True)
                self.assertEqual(gateway.profile_sessions.get("lab-agent"), gateway.sessions["lab-agent"])
                self.assertEqual(profile["profile_status"], "observed")
                self.assertEqual(profile["profile"]["agent_version"], version)
                self.assertEqual(profile["profile"]["platform"], f"linux/{arch}")
                self.assertGreater(profile["profile"]["cpu"]["logical_cpus"], 0)
                self.assertIsNotNone(profile["profile_observed_at"])
                from homelab_commander.host_client import HostClientError
                with self.assertRaisesRegex(HostClientError, "Agent not connected"):
                    await gateway.request("unknown-agent", {"operation": "service_status", "unit": "dbus.service"})
                with self.assertRaisesRegex(HostClientError, "Operation not implemented"):
                    await gateway.request("lab-agent", {"operation": "service_status", "unit": "--help.service"})
                unit = os.environ.get("ROOTINE_TEST_SYSTEMD_SERVICE")
                if unit:
                    direct = subprocess.check_output(
                        ["/usr/bin/systemctl", "--no-pager", "show", "--property=LoadState",
                         "--property=ActiveState", "--property=SubState", "--", unit], text=True, timeout=10,
                    )
                    expected_service = dict(line.split("=", 1) for line in direct.splitlines() if "=" in line)
                    self.assertNotEqual(expected_service.get("LoadState"), "not-found")
                    self.assertEqual(await asyncio.wait_for(gateway.request(
                        "lab-agent", {"operation": "service_status", "unit": unit}), 15),
                        {"unit": unit, **expected_service})
                import base64

                target = folder / "test-transfer"
                target.write_bytes(b"old")
                target.chmod(0o640)
                inode = target.stat().st_ino
                related = folder / "test-link"
                related.symlink_to(target)
                unrelated = folder / "other-file"
                unrelated.write_bytes(b"untouched")
                payload = b"rootine\x00\xff\n"
                encoded = base64.b64encode(payload).decode("ascii")
                written = await gateway.request("lab-agent", {
                    "operation": "file_write", "path": str(related), "content_base64": encoded,
                })
                self.assertEqual(written, {"status": "ok", "bytes": len(payload)})
                readback = await gateway.request("lab-agent", {"operation": "file_read", "path": str(target)})
                self.assertEqual(readback, {"status": "ok", "bytes": len(payload), "content_base64": encoded})
                self.assertEqual(target.read_bytes(), payload)
                self.assertTrue(related.is_symlink())
                self.assertEqual(target.stat().st_ino, inode)
                self.assertEqual(target.stat().st_mode & 0o777, 0o640)
                self.assertEqual(unrelated.read_bytes(), b"untouched")
                missing = await gateway.request("lab-agent", {
                    "operation": "file_read", "path": str(folder / "not-present"),
                })
                self.assertEqual(missing, {"status": "error", "code": "not_found"})
                await asyncio.wait_for(first[0].close(), 5)
                await asyncio.wait_for(wait_for_session(first), 10)
                result = await asyncio.wait_for(
                    gateway.request("lab-agent", {"operation": "health"}), 5)
                self.assertEqual(result, expected)
                # The profile is collected without a separate operator action.
                profile = registry.profiles.snapshot("lab-agent", current=True)
                self.assertEqual(gateway.profile_sessions.get("lab-agent"), gateway.sessions["lab-agent"])
                self.assertEqual(profile["profile_status"], "observed")
                self.assertEqual(profile["profile"]["agent_version"], version)
                self.assertEqual(profile["profile"]["platform"], f"linux/{arch}")
                self.assertGreater(profile["profile"]["cpu"]["logical_cpus"], 0)
                self.assertIsNotNone(profile["profile_observed_at"])

                # Commit the first event but lose its acknowledgement. The
                # enrolled Go agent must resend the same ID and timestamp.
                original_accept = registry.observations.accept
                received = []
                first_seen = asyncio.Event()
                replayed = asyncio.Event()
                def accept_and_lose_first_ack(agent_id, message):
                    ids = original_accept(agent_id, message)
                    received.append(message["events"][0])
                    if len(received) == 1:
                        first_seen.set()
                        raise ValueError("fixture drops the first acknowledgement")
                    replayed.set()
                    return ids

                registry.observations.accept = accept_and_lose_first_ack
                watch_id = "a" * 32
                outcome = await asyncio.wait_for(gateway.request(
                    "lab-agent", {"operation": "observation_start", "watch_id": watch_id,
                                  "unit": unit or "dbus.service", "duration_seconds": 30}), 10)
                self.assertEqual(outcome["watch_id"], watch_id)
                await asyncio.wait_for(first_seen.wait(), 10)
                await asyncio.wait_for(replayed.wait(), 15)
                self.assertEqual(received[1], received[0])
                self.assertEqual(registry.observations.list("lab-agent", watch_id, 10)["events"], received[:1])
                self.assertEqual(registry.observations.list("another", watch_id, 10)["events"], [])
            finally:
                if agent is not None and agent.returncode is None:
                    agent.kill()
                    await agent.wait()
                await runner.cleanup()
                registry.db.close()
