"""Gateway tests for explicit update and conservative result handling."""
import asyncio
from contextlib import contextmanager
import unittest

from homelab_commander.agent_update import AgentUpdateJobs
from homelab_commander.host_client import AgentRegistry, HostClientError


class Cache:
    @contextmanager
    def pin(self, version, platform):
        yield

    def resolve(self, version, platform):
        assert platform == "linux-amd64"
        return {"version": version, "artifact_url": "https://gateway.invalid/agent", "sha256": "a" * 64}


class Gateway:
    def __init__(self):
        self.registry = AgentRegistry(":memory:")
        self.original = object()
        self.sessions = {"test-agent": self.original}
        self.calls = []
        self.after = "1.1.0"
        self.replace = True
        self.drop_accepted = False
        self.confirm = True

    async def request(self, agent_id, request, *, expected):
        self.calls.append((agent_id, request, expected))
        assert self.sessions[agent_id] is expected
        if request["operation"] == "health":
            version = "1.0.0" if expected is self.original else self.after
            return {"status": "ok", "protocol": 1, "version": version, "platform": "linux/amd64"}
        if request["operation"] == "update_receipt":
            raise HostClientError("old agent has no receipt capability")
        if request["operation"] == "update":
            if self.replace:
                self.sessions[agent_id] = object()
            if self.drop_accepted:
                raise HostClientError("simulated disconnect")
            return {"status": "accepted", "version": request["version"]}
        assert request["operation"] == "update_confirm" and expected is not self.original
        return {"status": "confirmed", "version": request["version"]} if self.confirm else {}


class AgentUpdateJobsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = Gateway()
        self.addCleanup(self.gateway.registry.db.close)
        self.jobs = AgentUpdateJobs(self.gateway, Cache(), timeout=0.07, poll=0.002)
        self.addAsyncCleanup(self.jobs.close)

    async def finish(self, version="1.1.0"):
        initial = self.jobs.start("test-agent", version)
        self.assertEqual(initial["status"], "queued")
        job_id = initial["job_id"]
        self.assertEqual(self.jobs.start("test-agent", version), {"status": "busy", "job_id": job_id})
        self.assertEqual(self.jobs.status("other-agent", job_id), {"status": "not_found"})
        await asyncio.gather(*self.jobs.tasks)
        return self.jobs.status("test-agent", job_id)

    async def test_only_replacement_expected_version_with_confirm_passes(self):
        result = await self.finish()
        self.assertEqual(result["status"], "succeeded")
        calls = self.gateway.calls
        self.assertEqual([req["operation"] for _, req, _ in calls], ["health", "update_receipt", "update", "health", "update_confirm"])
        self.assertEqual(calls[-1][1]["sha256"], "a" * 64)

    async def test_same_session_cannot_be_credited(self):
        self.gateway.replace = False
        self.assertEqual((await self.finish())["status"], "unconfirmed")
        self.assertEqual([req["operation"] for _, req, _ in self.gateway.calls], ["health", "update_receipt", "update"])

    async def test_wrong_version_cannot_be_credited(self):
        self.gateway.after = "1.0.0"
        self.assertEqual((await self.finish())["status"], "unconfirmed")
        self.assertNotIn("update_confirm", [req["operation"] for _, req, _ in self.gateway.calls])

    async def test_without_confirmation_no_success_or_retry(self):
        self.gateway.confirm = False
        self.assertEqual((await self.finish())["status"], "unconfirmed")
        self.assertEqual([req["operation"] for _, req, _ in self.gateway.calls].count("update_confirm"), 1)

    async def test_disconnect_before_ack_can_complete_on_replacement(self):
        self.gateway.drop_accepted = True
        self.assertEqual((await self.finish())["status"], "succeeded")
        self.assertEqual([req["operation"] for _, req, _ in self.gateway.calls].count("update"), 1)

    async def test_plain_http_artifact_is_not_dispatched(self):
        class PlainCache(Cache):
            def resolve(self, version, platform):
                return {**super().resolve(version, platform), "artifact_url": "http://gateway.invalid/agent"}

        self.jobs.cache = PlainCache()
        self.assertEqual((await self.finish())["status"], "failed_before_switch")
        self.assertEqual([req["operation"] for _, req, _ in self.gateway.calls], ["health"])

    async def test_same_version_and_offline_do_not_switch(self):
        self.assertEqual((await self.finish("1.0.0"))["reason"], "already_installed")
        self.assertEqual(self.jobs.start("other-agent", "1.1.0")["reason"], "agent_not_connected")

    async def test_committed_outcomes_deliver_without_inventing_rollback_or_failure(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import Thread
        from homelab_commander.platform_webhooks import WebhookOutbox

        received = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(202)
                self.end_headers()
        receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        thread = Thread(target=receiver.serve_forever)
        thread.start()
        self.addCleanup(receiver.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(receiver.shutdown)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "outbox.sqlite3"
            config = {"receiver":{"url":f"http://127.0.0.1:{receiver.server_port}/",
                                  "events":["update.agent.succeeded","update.agent.failed"]}}
            box = WebhookOutbox(path, config=lambda: config)
            db = self.gateway.registry.db
            box.observe_agent_outcomes(db, source_identity=["fixture"])
            self.assertEqual((await self.finish())["status"], "succeeded")
            self.gateway.sessions["test-agent"] = self.gateway.original
            self.assertEqual((await self.finish("1.0.0"))["status"], "failed_before_switch")
            self.gateway.replace = False
            self.assertEqual((await self.finish())["status"], "unconfirmed")
            box.observe_agent_outcomes(db, source_identity=["fixture"])
            box = WebhookOutbox(path, config=lambda: config)
            box.observe_agent_outcomes(db, source_identity=["fixture"])
            while box.deliver_one(): pass
            events = {x["event_type"]: x["data"] for x in received}
            self.assertEqual(len(received), 2)
            self.assertEqual(events["update.agent.succeeded"]["old_version"], "1.0.0")
            self.assertEqual(events["update.agent.succeeded"]["candidate_version"], "1.1.0")
            self.assertEqual(events["update.agent.failed"]["rollback"], "not_needed")
            self.assertEqual(events["update.agent.failed"]["reason"], "already_installed")
            self.assertEqual(events["update.agent.failed"]["candidate_version"], "1.0.0")

    async def test_gateway_restart_marks_unfinished_job_unconfirmed(self):
        job = "a" * 32
        self.gateway.registry.db.execute("INSERT INTO agent_updates VALUES (?,?,?,'awaiting_reconnect',NULL)",
                                         (job, "test-agent", "1.1.0"))
        restarted = AgentUpdateJobs(self.gateway, Cache())
        self.assertEqual(restarted.status("test-agent", job)["reason"], "gateway_restarted")
        self.assertFalse(restarted.tasks)


class CommanderAgentUpdatesTests(unittest.TestCase):
    def test_update_and_status_stay_behind_six_generic_tools(self):
        from io import StringIO
        from unittest.mock import patch
        from homelab_commander.api_tools import public_tools
        from homelab_commander.server import Server, configured_registry

        env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET": "/tmp/fake.sock",
               "HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG": "/tmp/fake.conf"}
        with patch("homelab_commander.host_client._gateway_call", return_value={"status": "queued"}) as call:
            tools = configured_registry(env)
            server = Server(None, "local-operator", registry=tools, audit=StringIO(),
                            local_tools=frozenset(tools), local_writes=frozenset({"api_write"}))
            self.assertEqual(len(public_tools()), 6)

            def invoke(tool, operation, parameters):
                return server._call({"name": tool, "arguments": {"operation": operation, "parameters": parameters}})

            args = {"agent_id": "lab", "version": "v1.2.3"}
            for invalid in (dict(args, agent_id="lab,other"), dict(args, version="latest"),
                            dict(args, artifact_url="https://untrusted.invalid")):
                self.assertTrue(invoke("operation_execute", "host-agent.update", invalid)["isError"])
            self.assertEqual(call.call_count, 0)
            self.assertFalse(invoke("operation_execute", "host-agent.update", args)["isError"])
            call.assert_called_once_with("lab", {"operation": "update_start", "version": "v1.2.3"})
            job = "a" * 32
            self.assertFalse(invoke("operation_job", "host-agent.update_status", {"agent_id": "lab", "job_id": job})["isError"])
            call.assert_called_with("lab", {"operation": "update_status", "job_id": job})


class ReceiptGateway(Gateway):
    def __init__(self):
        super().__init__()
        self.receipt_status = None
        self.job = None
        self.sha = "a" * 64
        self.candidate = "1.1.0"
        self.confirm_observed = False
        self.auto_success = False

    async def request(self, agent_id, request, *, expected):
        if request["operation"] == "update_receipt":
            self.calls.append((agent_id, request, expected))
            if self.job is None or self.receipt_status is None:
                return {"status": "not_found"}
            return {"status": self.receipt_status, "job_id": self.job,
                    "version": self.candidate, "sha256": self.sha,
                    "previous_sha256": "b" * 64}
        if request["operation"] == "update":
            self.job = request["job_id"]
        response = await super().request(agent_id, request, expected=expected)
        if request["operation"] == "update_confirm" and response.get("status") == "confirmed":
            self.confirm_observed = True
            if self.auto_success:
                self.receipt_status = "succeeded"
        return response


class NativeReceiptGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = str(Path(temporary.name) / "gateway.sqlite")
        self.gateway = ReceiptGateway()
        self.gateway.registry.db.close()
        self.gateway.registry = AgentRegistry(self.db_path)
        self.addCleanup(lambda: self.gateway.registry.db.close())
        self.jobs = AgentUpdateJobs(self.gateway, Cache(), timeout=.15, poll=.003)
        self.addAsyncCleanup(self.jobs.close)

    async def finish(self):
        initial = self.jobs.start("test-agent", "1.1.0")
        await asyncio.gather(*self.jobs.tasks)
        return self.jobs.status("test-agent", initial["job_id"])

    async def test_native_success_requires_terminal_receipt_not_only_confirmation(self):
        result = await self.finish()
        self.assertTrue(self.gateway.confirm_observed)
        self.assertEqual(result["status"], "unconfirmed")
        self.gateway.receipt_status = "succeeded"
        await self.jobs.reconcile_receipts()
        self.assertEqual(self.jobs.status("test-agent", result["job_id"])["status"], "succeeded")
        self.assertEqual(self.gateway.registry.db.execute(
            "SELECT count(*) FROM agent_update_evidence WHERE status='succeeded'").fetchone()[0], 1)

    async def test_matching_confirmed_rollback_after_gateway_restart_emits_real_http(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import Thread
        from homelab_commander.platform_webhooks import WebhookOutbox

        self.gateway.after = "1.0.0"
        result = await self.finish()
        self.assertEqual(result["status"], "unconfirmed")
        original_job = result["job_id"]
        self.assertEqual(self.gateway.job, original_job)
        await self.jobs.close()
        # Simulate a genuine restarted gateway opening the persisted SQLite state.
        self.gateway.registry.db.close()
        self.gateway.registry = AgentRegistry(self.db_path)
        restarted = AgentUpdateJobs(self.gateway, Cache(), timeout=.15, poll=.003)
        self.addAsyncCleanup(restarted.close)
        received = []
        class Sink(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with TemporaryDirectory() as td:
            box = WebhookOutbox(Path(td) / "outbox.sqlite", config=lambda: {
                "sink": {"url": f"http://127.0.0.1:{server.server_port}/sink",
                         "events": ["update.agent.failed", "update.agent.succeeded"]}})
            db = self.gateway.registry.db
            box.observe_agent_outcomes(db, source_identity="same")
            # A receipt with wrong artifact digest is not evidence.
            self.gateway.receipt_status = "rolled_back"
            self.gateway.sha = "c" * 64
            await restarted.reconcile_receipts()
            self.assertEqual(restarted.status("test-agent", original_job)["status"], "unconfirmed")
            restarted.receipt_checked.clear()
            self.gateway.sha = "a" * 64
            # A matching receipt still requires the authenticated restored version.
            self.gateway.after = "9.9.9"
            await restarted.reconcile_receipts()
            self.assertEqual(restarted.status("test-agent", original_job)["status"], "unconfirmed")
            self.gateway.after = "1.0.0"
            restarted.receipt_checked.clear()
            await restarted.reconcile_receipts()
            self.assertEqual(restarted.status("test-agent", original_job)["status"], "rolled_back")
            box.observe_agent_outcomes(db, source_identity="same")
            box.observe_agent_outcomes(db, source_identity="same")
            while box.deliver_one(): pass
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["event_type"], "update.agent.failed")
            self.assertEqual(received[0]["data"]["rollback"], "confirmed")
            self.assertEqual(received[0]["data"]["old_version"], "1.0.0")
            self.assertEqual(received[0]["data"]["candidate_version"], "1.1.0")
            self.assertEqual(db.execute("SELECT count(*) FROM agent_update_evidence WHERE job_id=?",
                                        (original_job,)).fetchone()[0], 1)

    async def test_native_rollback_failure_is_not_confirmed_recovery(self):
        self.gateway.after = "1.0.0"
        self.gateway.receipt_status = "rollback_failed"
        result = await self.finish()
        self.assertEqual(result["status"], "rollback_failed")
        self.assertEqual(result["reason"], "native_rollback_failed")
