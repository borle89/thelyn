import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from unittest.mock import patch

from homelab_commander import platform_events as contract, platform_webhooks as outgoing, webhook_out


class Clock:
    def __init__(self):
        self.now = 1800000000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "outbox.sqlite3"
        self.clock = Clock()
        self.config = {}
        self.sent = []
        self.responses = []

        def send(row, payload, **kwargs):
            self.sent.append((row["url"], payload, kwargs))
            return self.responses.pop(0) if self.responses else {
                "state": "delivered", "http_status": 200, "error": None,
            }
        self.send = send
        self.box = outgoing.WebhookOutbox(self.path, config=lambda: self.config, clock=self.clock, sender=send)

    def destination(self, name, events, **kwargs):
        self.config[name] = {"url": "http://example.invalid/" + name, "events": events, **kwargs}

    def test_commander_release_available_uses_current_version_and_fresh_catalog(self):
        from homelab_commander.release_check import normalize_releases
        self.destination("updates", ["update.commander.available"])
        releases = normalize_releases([{"tag_name":"v0.10.0","draft":False,"prerelease":False,"assets":[]},
                                       {"tag_name":"v0.11.0-rc.1","draft":False,"prerelease":True,"assets":[]}])
        self.box.observe_commander_release(releases,"0.9.0",status="stale")
        self.box.observe_commander_release(releases,None,status="fresh")
        self.box.observe_commander_release(releases,"0.10.0",status="fresh")
        self.assertFalse(self.box.deliver_one())
        self.box.observe_commander_release(releases,"0.9.0",status="fresh")
        self.box.observe_commander_release(releases,"0.9.0",status="fresh")
        self.assertTrue(self.box.deliver_one())
        self.assertFalse(self.box.deliver_one())
        self.assertEqual(self.sent[0][1]["data"]["candidate_version"], "v0.10.0")
        self.box.observe_commander_release(releases,"0.10.0",status="fresh",preview=True)
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent[1][1]["data"]["candidate_version"], "v0.11.0-rc.1")

    def test_select_independent_destinations_and_explicit_test_send(self):
        self.destination("one", ["agent.paired"], headers={"X-Auth": "private-token"})
        self.destination("two", ["agent.paired", "agent.unreachable"],
                         payload={"id": {"$field": "event_id"}, "who": {"$field": "data.agent_id"}})
        self.destination("disabled", ["agent.paired"], enabled=False)
        self.destination("other", ["approval.requested"])
        event = self.box.publish("agent.paired", {"agent_id": "lab"})
        self.assertTrue(self.box.deliver_one())
        self.assertTrue(self.box.deliver_one())
        self.assertFalse(self.box.deliver_one())
        calls = {url.rsplit("/", 1)[-1]: (payload, flags) for url, payload, flags in self.sent}
        self.assertEqual(set(calls), {"one", "two"})
        self.assertEqual(calls["one"][0]["event_id"], event)
        self.assertEqual(calls["two"][0], {"id": event, "who": "lab"})
        self.assertEqual(calls["one"][1]["event_id"], event)
        self.assertNotIn("private-token", json.dumps(self.box.history()))
        self.assertNotIn("example.invalid", json.dumps(self.box.history()))
        test = self.box.test("disabled")
        self.assertTrue(test["test"])
        self.assertEqual(self.box.status("disabled")["last_delivery"]["state"], "pending")
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent[-1][1]["event_type"], "webhook.test")
        self.assertTrue(self.sent[-1][2]["allow_disabled"])

    def test_retry_schedule_identical_event_id_and_final_outcome(self):
        self.destination("retry", ["agent.paired"])
        self.responses.extend([
            {"state": "transient", "http_status": 503, "error": "http_error"},
            {"state": "transient", "http_status": 429, "error": "http_error"},
            {"state": "transient", "http_status": None, "error": "delivery_unconfirmed"},
            {"state": "delivered", "http_status": 202, "error": None},
        ])
        event = self.box.publish("agent.paired", {"agent_id": "lab"}, dedup_key="paired-lab")
        self.assertEqual(event, self.box.publish("agent.paired", {"agent_id": "lab"}, dedup_key="paired-lab"))
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.box.status("retry")["last_delivery"]["state"], "retry")
        for delay in (30, 120, 600):
            self.clock.advance(delay - 1)
            self.assertFalse(self.box.deliver_one())
            self.clock.advance(1)
            self.assertTrue(self.box.deliver_one())
        self.assertFalse(self.box.deliver_one())
        self.assertEqual(len(self.sent), 4)
        self.assertEqual({flags["event_id"] for _, _, flags in self.sent}, {event})
        self.assertEqual(len({json.dumps(body, sort_keys=True) for _, body, _ in self.sent}), 1)
        history = self.box.history(destination="retry")
        self.assertEqual([x["attempt"] for x in history], [4, 3, 2, 1])
        self.assertEqual(history[0]["state"], "delivered")
        self.clock.advance(7 * 86400 + 1)
        self.box.prune()
        self.assertEqual(self.box.history(), [])
        self.assertIsNone(self.box.status("retry")["last_delivery"])
        self.assertEqual(self.box.publish("agent.paired", {"agent_id": "lab"}, dedup_key="paired-lab"), event)
        self.assertFalse(self.box.deliver_one())

    def test_permanent_failure_no_retry_and_changed_destination_never_redirects_old_event(self):
        self.destination("bad", ["agent.paired"])
        self.box.publish("agent.paired", {"agent_id": "lab"})
        self.config["bad"]["url"] = "http://different.invalid/"
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.box.status("bad")["last_delivery"]["error"], "destination_configuration_changed")
        self.clock.advance(600)
        self.assertFalse(self.box.deliver_one())
        self.responses.append({"state": "permanent", "http_status": 403, "error": "http_error"})
        self.box.publish("agent.paired", {"agent_id": "other"})
        self.assertTrue(self.box.deliver_one())
        self.clock.advance(600)
        self.assertFalse(self.box.deliver_one())

    def test_configuration_state_and_history_for_removed_destination(self):
        self.destination("bad", ["agent.paired"], headers={"X-Test": "line\nfeed"})
        self.assertEqual(self.box.status("bad")["configuration"], "invalid")
        self.destination("bad", ["agent.paired"])
        self.box.publish("agent.paired", {"agent_id": "lab"})
        self.assertTrue(self.box.deliver_one())
        self.config.pop("bad")
        self.assertEqual(self.box.status("bad")["configuration"], "removed")
        self.assertEqual(len(self.box.history(destination="bad", limit=1, offset=0)), 1)
        self.assertEqual(self.box.history(destination="bad", limit=1, offset=1), [])

    def test_exhaustion_and_interrupted_worker_no_second_event(self):
        self.destination("retry", ["agent.paired"])
        self.responses.extend([{"state": "transient", "http_status": None, "error": "delivery_unconfirmed"}] * 4)
        identity = self.box.publish("agent.paired", {"agent_id": "lab"})
        for delay in (0, 30, 120, 600):
            self.clock.advance(delay)
            self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.box.status("retry")["last_delivery"]["state"], "failed")
        self.clock.advance(600)
        self.assertFalse(self.box.deliver_one())
        next_id = self.box.publish("agent.paired", {"agent_id": "another"})
        claim = self.box._claim()
        self.assertEqual(claim["event_id"], next_id)
        # Another process reopens the same durable state after a missing result.
        reopened = outgoing.WebhookOutbox(self.path, config=lambda: self.config, clock=self.clock, sender=self.send)
        self.clock.advance(outgoing.LEASE_SECONDS)
        self.assertFalse(reopened.deliver_one())
        self.assertEqual(reopened.history()[0]["error"], "worker_interrupted")
        self.clock.advance(30)
        self.assertTrue(reopened.deliver_one())
        self.assertEqual(self.sent[-1][2]["event_id"], next_id)
        self.assertNotEqual(identity, next_id)

    def test_agent_grace_and_matching_resolution_plus_update_dedup(self):
        self.destination("events", ["agent.paired", "agent.unreachable", "agent.reachable", "agent.update_available"])
        self.box.seed_agents({"existing"})
        self.box.observe_connections({"existing"}, {"existing"})
        self.assertFalse(self.box.deliver_one())
        self.box.observe_connections({"existing"}, set())
        self.clock.advance(29)
        self.box.observe_connections({"existing"}, {"existing"})
        self.assertFalse(self.box.deliver_one())
        self.box.observe_connections({"existing"}, set())
        self.clock.advance(29)
        self.box.observe_connections({"existing"}, set())
        self.assertFalse(self.box.deliver_one())
        self.clock.advance(1)
        self.box.observe_connections({"existing"}, set())
        self.box.observe_connections({"existing"}, set())
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent[-1][1]["event_type"], "agent.unreachable")
        incident = self.sent[-1][1]["data"]["incident_id"]
        self.box.observe_connections({"existing"}, {"existing"})
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent[-1][1]["event_type"], "agent.reachable")
        self.assertEqual(self.sent[-1][1]["data"]["incident_id"], incident)
        self.box.observe_connections({"existing", "fresh"}, {"existing", "fresh"})
        self.assertTrue(self.box.deliver_one())
        self.assertEqual(self.sent[-1][1]["event_type"], "agent.paired")
        self.assertEqual(self.sent[-1][1]["data"]["agent_id"], "fresh")
        items = [{"agent_id": "fresh", "connection": "connected", "installed": "v1.0.0", "available": "v1.1.0", "newer": True}]
        self.box.observe_agent_updates(items)
        self.box.observe_agent_updates(items)
        self.assertTrue(self.box.deliver_one())
        event = self.sent[-1][1]
        self.assertEqual(event["event_type"], "agent.update_available")
        self.assertEqual(event["data"]["candidate_version"], "v1.1.0")
        self.assertFalse(self.box.deliver_one())
        # An existing baseline is not replayed after a gateway restart.
        self.box.seed_agents({"existing", "fresh"})
        self.box.observe_connections({"existing", "fresh"}, {"existing", "fresh"})
        self.assertFalse(self.box.deliver_one())

    def test_catalogue_examples_valid_and_reserved_sources_distinct(self):
        data = contract.catalogue()
        selectable = [row for row in data["events"] if row["selectable"]]
        self.assertEqual({row["group"] for row in selectable},
                         {"agent", "approval", "update", "triage", "turnback", "incident", "integrity"})
        self.assertEqual(len({row["event_type"] for row in data["events"]}), len(data["events"]))
        documentation = (Path(__file__).resolve().parents[1] / "docs" / "OUTGOING-WEBHOOKS.md").read_text()
        for row in data["events"]:
            self.assertEqual(contract.make_event(row["event_type"], row["example"]["data"], 1767225600,
                                                 event_id=row["example"]["event_id"]), row["example"])
            self.assertIn("### `" + row["event_type"] + "`", documentation)
            self.assertIn(row["trigger"], documentation)
            self.assertIn(json.dumps(row["example"], indent=2, ensure_ascii=False), documentation)
        self.assertEqual({row["event_type"] for row in selectable if row["source"] != "reserved"},
                         {"agent.paired", "agent.unreachable", "agent.reachable", "agent.update_available", "triage.completed",
                          "approval.requested", "approval.granted", "approval.denied", "approval.expired",
                      "approval.pause_started", "approval.pause_ended",
                      "update.agent.succeeded", "update.agent.failed", "update.commander.available",
                      "update.commander.succeeded", "update.commander.failed", "update.tune.available",
                      "update.tune.succeeded", "update.tune.failed", "turnback.backup_succeeded", "turnback.backup_failed",
                      "turnback.recovery_activated", "turnback.recovery_succeeded", "turnback.recovery_failed",
                      "platform.incident", "platform.resolved",
                      "integrity.signature_failed", "integrity.runtime_changed", "integrity.resolved"})
        with self.assertRaises(ValueError):
            contract.make_event("agent.paired", {"agent_id": "lab", "raw_log": "not permitted"}, self.clock())
        with self.assertRaises(ValueError):
            outgoing.render_payload({"bad": {"$field": "data.password"}}, contract.make_event(
                "agent.paired", {"agent_id": "lab"}, self.clock()))


class RealDeliveryTests(unittest.TestCase):
    def test_real_http_transient_retry_preserves_id_and_permanent_response_stops(self):
        calls = []
        statuses = iter((503, 429, 202, 401))

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                calls.append((self.headers.get("X-Thelyn-Event-ID"),
                              json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(next(statuses))
                self.end_headers()

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            clock = Clock()
            box = outgoing.WebhookOutbox(Path(work) / "events.sqlite", clock=clock, config=lambda: {
                "test": {"url": f"http://127.0.0.1:{srv.server_port}/", "events": ["agent.paired"]}})
            try:
                identity = box.publish("agent.paired", {"agent_id": "lab"})
                self.assertTrue(box.deliver_one())
                self.assertEqual(box.status("test")["last_delivery"]["state"], "retry")
                clock.advance(30)
                self.assertTrue(box.deliver_one())
                clock.advance(120)
                self.assertTrue(box.deliver_one())
                self.assertEqual(box.status("test")["last_delivery"]["state"], "delivered")
                self.assertEqual({header for header, body in calls}, {identity})
                self.assertTrue(all(body["event_id"] == identity for _, body in calls))
                box.publish("agent.paired", {"agent_id": "other"})
                self.assertTrue(box.deliver_one())
                self.assertEqual(box.status("test")["last_delivery"]["state"], "failed")
                clock.advance(600)
                self.assertFalse(box.deliver_one())
            finally:
                srv.shutdown()
                thread.join(timeout=3)

    def test_real_loopback_headers_and_generic_operator_entry_point(self):
        from homelab_commander.api_tools import public_tools
        from homelab_commander.server import Server, configured_registry
        calls = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                calls.append((self.headers.get("X-Custom"), self.headers.get("X-Thelyn-Event-ID"),
                              json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(202)
                self.end_headers()
                self.wfile.write(b"receiver-secret-body")

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            config = Path(work) / "output.json"
            config.write_text(json.dumps({"destinations": {"lab": {
                "url": f"http://127.0.0.1:{srv.server_port}/",
                "headers": {"X-Custom": "synthetic-token"}, "events": ["agent.paired"],
            }}}))
            config.chmod(0o600)
            state = Path(work) / "events.sqlite"
            env = {webhook_out.ENV: str(config), outgoing.STATE_ENV: str(state)}
            try:
                with patch.dict(os.environ, env, clear=True):
                    registry = configured_registry(env)
                    server = Server(None, "local-operator", registry=registry, audit=StringIO(),
                                    local_tools=frozenset(registry), local_writes=frozenset({"api_write"}))
                    self.assertEqual(len(public_tools()), 6)
                    request = server._call({"name": "operation_discover", "arguments": {"module": "webhook-out"}})
                    self.assertFalse(request["isError"])
                    names = {row["id"] for row in json.loads(request["content"][0]["text"])["operations"]}
                    self.assertTrue({"webhook-out.test_send", "webhook-out.event_catalogue",
                                     "webhook-out.delivery_history", "webhook-out.delivery_status"} <= names)
                    response = server._call({"name": "operation_execute", "arguments": {
                        "operation": "webhook-out.test_send", "parameters": {"destination": "lab"}}})
                    self.assertFalse(response["isError"], response)
                    event = json.loads(response["content"][0]["text"])
                    self.assertEqual(event["state"], "pending")
                    self.assertEqual(calls, [])
                    self.assertTrue(outgoing.from_env().deliver_one())
                    info = server._call({"name": "operation_query", "arguments": {
                        "operation": "webhook-out.delivery_status", "parameters": {"destination": "lab"}}})
                    self.assertFalse(info["isError"], info)
                    self.assertEqual(json.loads(info["content"][0]["text"])["last_delivery"]["state"], "delivered")
                    self.assertNotIn("synthetic-token", str(info))
                    self.assertNotIn("receiver-secret-body", str(info))
                    self.assertEqual(calls[0][0], "synthetic-token")
                    self.assertEqual(calls[0][1], event["event_id"])
                    self.assertEqual(calls[0][2]["event_type"], "webhook.test")
                    history = server._call({"name": "operation_query", "arguments": {
                        "operation": "webhook-out.delivery_history", "parameters": {"limit": 1}}})
                    self.assertFalse(history["isError"], history)
                    page = json.loads(history["content"][0]["text"])
                    self.assertEqual(page["history"][0]["event_id"], event["event_id"])
                    self.assertIsNone(page["next_offset"])
            finally:
                srv.shutdown()
                thread.join(timeout=3)


# The gateway-link dependency is optional in the core-only CI jobs.
import asyncio
import importlib.util
import socket


@unittest.skipUnless(all(importlib.util.find_spec(n) for n in ("aiohttp", "cryptography")),
                     "agent-link dependencies required")
class GatewayEmitterTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_enrollment_and_disconnect_emit_via_optional_gateway_tracker(self):
        from aiohttp import ClientSession
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from homelab_commander import host_client

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            registry = host_client.AgentRegistry(folder / "agents.sqlite")
            self.addCleanup(registry.db.close)
            clock = Clock()
            notifications = []

            def send(row, payload, **flags):
                notifications.append(payload)
                return {"state": "delivered", "http_status": 202, "error": None}

            box = outgoing.WebhookOutbox(
                folder / "out.sqlite", clock=clock, sender=send,
                config=lambda: {"lab": {"url": "http://example.invalid/", "events": [
                    "agent.paired", "agent.unreachable", "agent.reachable"]}},
            )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            path = folder / "gateway.sock"
            with patch.object(outgoing, "from_env", return_value=box):
                gateway = asyncio.create_task(host_client.serve_agent_gateway(
                    registry, bind="127.0.0.1", port=port, tls=None, socket_path=path))
                try:
                    ready = False
                    for _ in range(100):
                        if path.exists():
                            try:
                                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                                writer.close()
                                await writer.wait_closed()
                                ready = True
                                break
                            except OSError:
                                pass
                        await asyncio.sleep(.02)
                    self.assertTrue(ready, "gateway HTTP listener did not become ready")
                    identity = "fixture-agent"
                    key = Ed25519PrivateKey.generate()
                    async with ClientSession() as session:
                        async with session.post(f"http://127.0.0.1:{port}/agent/enroll", json={
                            "code": registry.issue(identity),
                            "public_key": host_client._encode_link(key.public_key().public_bytes_raw()),
                        }) as response:
                            self.assertEqual(response.status, 201)

                        async def connect():
                            ws = await session.ws_connect(f"http://127.0.0.1:{port}/agent/connect")
                            nonce = host_client._decode_link((await ws.receive_json())["nonce"], 32)
                            sig = key.sign(b"commander-agent-wss-v1\x00" + nonce)
                            await ws.send_json({"type": "authenticate", "agent_id": identity,
                                                "signature": host_client._encode_link(sig)})
                            self.assertEqual((await ws.receive_json())["type"], "ready")
                            return ws

                        async def wait_for_event(kind):
                            for _ in range(60):
                                while await asyncio.to_thread(box.deliver_one):
                                    pass
                                if any(event["event_type"] == kind for event in notifications):
                                    return next(event for event in notifications if event["event_type"] == kind)
                                await asyncio.sleep(.1)
                            self.fail(f"Gateway emitter did not enqueue {kind}")

                        ws = await connect()
                        try:
                            await wait_for_event("agent.paired")
                        finally:
                            await ws.close()

                        def disconnected():
                            with box._connect() as con:
                                row = con.execute("SELECT offline_since FROM outgoing_agent_state WHERE agent_id=?",
                                                  (identity,)).fetchone()
                                return row is not None and row["offline_since"] is not None
                        for _ in range(60):
                            if await asyncio.to_thread(disconnected):
                                break
                            await asyncio.sleep(.1)
                        self.assertTrue(await asyncio.to_thread(disconnected))
                        clock.advance(outgoing.AGENT_GRACE_SECONDS)
                        failed = await wait_for_event("agent.unreachable")
                        ws = await connect()
                        try:
                            recovered = await wait_for_event("agent.reachable")
                            self.assertEqual(failed["data"]["incident_id"], recovered["data"]["incident_id"])
                            self.assertEqual(len(notifications), 3)
                        finally:
                            await ws.close()
                finally:
                    gateway.cancel()
                    await asyncio.gather(gateway, return_exceptions=True)
