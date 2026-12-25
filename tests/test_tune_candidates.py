import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.tune_candidates import TuneCandidates, check_interval, CHECK_INTERVAL


REPORT = {"status": "checked_cached", "manager": "apt", "metadata": "local_cache",
          "packages": [{"name": "openssl", "installed_version": "1", "available_version": "2"}],
          "truncated": False}


class Registry:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS agent(agent_id TEXT PRIMARY KEY)")
        self.db.execute("INSERT OR IGNORE INTO agent VALUES ('agent')")
        self.db.commit()


class Gateway:
    def __init__(self, path):
        self.registry = Registry(path)
        self.sessions = {"agent": object()}
        self.calls = []
        self.failure = None

    async def request(self, identity, request, *, expected):
        self.calls.append((identity, request))
        assert self.sessions[identity] is expected
        if self.failure:
            raise self.failure
        return REPORT


class TuneCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_six_hour_check_restart_and_manual_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.sqlite"
            now = [1000]
            gateway = Gateway(path)
            cache = TuneCandidates(gateway, interval=CHECK_INTERVAL, clock=lambda: now[0])
            self.assertEqual(cache.snapshot("agent")["status"], "unchecked")
            await cache.tick()
            self.assertEqual(gateway.calls, [("agent", {"operation": "package_check"})])
            initial = cache.snapshot("agent")
            self.assertEqual(initial["evidence_state"], "fresh")
            self.assertEqual(initial["report"], REPORT)
            self.assertEqual(initial["next_due"], 1000 + CHECK_INTERVAL)
            gateway.registry.db.close()

            # Restart process and retain findings and schedule. No new query
            # until due, but a manual read explicitly checks now.
            gateway = Gateway(path)
            cache = TuneCandidates(gateway, interval=CHECK_INTERVAL, clock=lambda: now[0])
            self.assertEqual(cache.snapshot("agent"), initial)
            now[0] += CHECK_INTERVAL - 1
            await cache.tick()
            self.assertEqual(gateway.calls, [])
            now[0] += 1
            self.assertEqual(cache.snapshot("agent")["evidence_state"], "stale")
            await cache.tick()
            self.assertEqual(len(gateway.calls), 1)
            await cache.refresh("agent", force=True)
            self.assertEqual(len(gateway.calls), 2)
            gateway.registry.db.close()

    async def test_offline_failure_preserves_evidence_not_up_to_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = Gateway(Path(tmp) / "registry")
            now = [1]
            cache = TuneCandidates(gateway, interval=10, clock=lambda: now[0])
            await cache.tick()
            now[0] += 1
            gateway.sessions.clear()
            await cache.tick()
            offline = cache.snapshot("agent")
            self.assertEqual(offline["connection"], "offline")
            self.assertEqual(offline["evidence_state"], "stale")
            self.assertEqual(offline["report"], REPORT)
            self.assertEqual(len(gateway.calls), 1)
            gateway.sessions["agent"] = object()
            gateway.failure = host_client.HostClientError("Agent disconnected")
            await cache.refresh("agent", force=True)
            failure = cache.snapshot("agent")
            self.assertEqual(failure["status"], "unavailable")
            self.assertEqual(failure["evidence_state"], "stale")
            self.assertEqual(failure["last_success"], 1)
            self.assertEqual(failure["last_attempt"], 2)
            self.assertEqual(failure["report"], REPORT)
            gateway.failure = host_client.HostClientError("Installed agent does not support native package checks")
            await cache.refresh("agent", force=True)
            self.assertEqual(cache.snapshot("agent")["status"], "unsupported")
            gateway.registry.db.close()

    async def test_new_offline_agent_not_consumed_and_invalid_reply_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            gateway = Gateway(Path(tmp) / "registry")
            gateway.sessions.clear()
            cache = TuneCandidates(gateway)
            await cache.tick()
            self.assertEqual(cache.snapshot("agent")["status"], "unchecked")
            gateway.sessions["agent"] = object()
            await cache.tick()
            self.assertEqual(cache.snapshot("agent")["status"], "checked_cached")
            async def malformed(*args, **kwargs):
                return {"status": "checked_cached", "packages": "not a report"}
            gateway.request = malformed
            await cache.refresh("agent", force=True)
            self.assertEqual(cache.snapshot("agent")["status"], "unavailable")
            self.assertEqual(cache.snapshot("agent")["evidence_state"], "stale")
            self.assertEqual(cache.snapshot("agent")["report"], REPORT)
            gateway.registry.db.close()

    def test_operator_generic_read_cache_and_config(self):
        self.assertEqual(check_interval({}), 21600)
        self.assertEqual(check_interval({"HOMELAB_COMMANDER_TUNE_CHECK_INTERVAL_SECONDS": "120"}), 120)
        self.assertEqual(check_interval({"HOMELAB_COMMANDER_TUNE_CHECK_INTERVAL_SECONDS": "-5"}), 21600)
        cached = {"status": "checked_cached", "evidence_state": "fresh", "report": REPORT}
        with patch.object(host_client, "_configured_agent_links", return_value={"box": "agent"}), \
             patch.object(host_client, "_gateway_call", return_value=cached) as call:
            self.assertEqual(host_client.package_candidates("box"), {"target": "box", **cached})
            call.assert_called_once_with("agent", {"operation": "package_candidates"})
            self.assertIn("package_candidates", [x[0] for x in host_client.host_agent_api_operations()["read"]])

class TuneWebhookEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_http_candidate_event_from_successful_cache_report(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from homelab_commander.platform_webhooks import WebhookOutbox
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as srv:
            root = Path(work)
            gateway = Gateway(root / "registry")
            now = [1800000000]
            cache = TuneCandidates(gateway, interval=10, clock=lambda: now[0])
            box = WebhookOutbox(root / "outbox", clock=lambda: now[0], config=lambda: {
                "sink": {"url": f"http://127.0.0.1:{srv.server_port}/",
                         "events": ["update.tune.available"]}})
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                box.observe_tune_package_candidates("agent", cache.snapshot("agent"))
                self.assertFalse(box.deliver_one())
                await cache.tick()
                box.observe_tune_package_candidates("agent", cache.snapshot("agent"))
                self.assertTrue(box.deliver_one())
                self.assertEqual(received[0]["data"], {
                    "component": "apt:openssl", "target": "agent.agent",
                    "old_version": "1", "candidate_version": "2", "outcome": "available"})
                self.assertEqual(received[0]["event_type"], "update.tune.available")
                now[0] += 11
                box.observe_tune_package_candidates("agent", cache.snapshot("agent"))
                self.assertFalse(box.deliver_one())
                await cache.tick()
                box.observe_tune_package_candidates("agent", cache.snapshot("agent"))
                self.assertFalse(box.deliver_one())  # same candidate deduplicated
                gateway.failure = host_client.HostClientError("Agent disconnected")
                await cache.refresh("agent", force=True)
                box.observe_tune_package_candidates("agent", cache.snapshot("agent"))
                self.assertFalse(box.deliver_one())
            finally:
                gateway.registry.db.close()
                srv.shutdown()
                thread.join(timeout=3)
