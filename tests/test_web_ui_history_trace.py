"""Actual Trace collection and incident detail HTTP through isolated fixtures."""
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
from socketserver import UnixStreamServer
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from homelab_commander import history
from homelab_commander.history_store import Store
from homelab_commander.history_trace import incidents, inventory_coverage
from homelab_commander.history_worker import cycle
from homelab_commander.web_ui import OperatorAuth, make_server
from homelab_commander.webhooks import CONFIG, Inbox


class TraceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = Store(self.folder / "history.sqlite")
        self.now = datetime.now(timezone.utc)

    def test_inventory_changes_via_real_passive_mcp_and_operator_detail(self):
        socket_path = self.folder / "docker.sock"
        response = {"status": 200, "items": []}
        requests = []
        class DockerHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                requests.append(self.path)
                data = json.dumps(response["items"]).encode()
                self.send_response(response["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        daemon = UnixStreamServer(str(socket_path), DockerHandler)
        thread = threading.Thread(target=daemon.serve_forever)
        thread.start()
        self.addCleanup(daemon.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(daemon.shutdown)
        def container(ident, name, state):
            return {"Id": ident * 64, "Names": ["/" + name], "State": state, "Env": ["secret-value"]}
        env = {"HOMELAB_COMMANDER_DOCKER_SOCKET": str(socket_path)}
        with patch.dict(os.environ, env):
            response["items"] = [container("a", "web", "running"), container("b", "cache", "running")]
            first = cycle(self.store, environ=env, now=self.now)
            self.assertEqual(first["inserted"], 0)
            response["items"] = [container("a", "web", "exited"), container("c", "db", "running")]
            second = cycle(self.store, environ=env, now=self.now + timedelta(seconds=1))
            self.assertEqual(second["inserted"], 3)
            response["items"] = [container("a", "web", "running"), container("a", "web", "running")]
            partial = cycle(self.store, environ=env, now=self.now + timedelta(seconds=2))
            self.assertEqual(partial["inserted"], 0)
            self.assertEqual(inventory_coverage(self.store)[0]["status"], "partial")
            response["status"] = 503
            unavailable = cycle(self.store, environ=env, now=self.now + timedelta(seconds=3))
            self.assertEqual(unavailable["inserted"], 0)
            self.assertEqual(inventory_coverage(self.store)[0]["status"], "unavailable")
            response["status"] = 200
            response["items"] = [container("a", "web", "running"), container("c", "db", "running")]
            final = cycle(self.store, environ=env, now=self.now + timedelta(seconds=4))
            self.assertEqual(final["inserted"], 1)
        self.assertEqual(requests, ["/containers/json?all=1"] * 5)
        cycle(self.store, environ={}, now=self.now + timedelta(seconds=5))
        self.assertEqual(inventory_coverage(self.store)[0]["status"], "not configured")
        rows, _ = self.store.page({"kind": "inventory_change"})
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r["actor"] is None for r in rows))
        changed = next(r for r in rows if r["event"] == "changed: web")
        detail = self.store.event_detail(changed["source"], changed["_detail_key"])
        self.assertEqual(detail["detail"]["changed_fields"], ["state"])
        self.assertNotIn("secret-value", repr(detail))
        # The web entry point reads persisted data without probing Docker.
        token = self.folder / "operator"; token.write_text("test-operator-key")
        def no_read(args):
            raise AssertionError("Trace GET must not probe infrastructure")
        ui = make_server("127.0.0.1", 0, {"operations": []}, read=no_read,
                         operator=OperatorAuth(token), history_store_path=self.store.path)
        thread2 = threading.Thread(target=ui.serve_forever)
        thread2.start()
        self.addCleanup(ui.server_close)
        self.addCleanup(thread2.join, 3)
        self.addCleanup(ui.shutdown)
        def get(uri, auth=True):
            conn = HTTPConnection("127.0.0.1", ui.server_port, timeout=5)
            try:
                conn.request("GET", uri, headers={"Authorization": "Bearer test-operator-key"} if auth else {})
                r = conn.getresponse()
                return r.status, r.read().decode()
            finally:
                conn.close()
        self.assertEqual(get("/operator/history/trace", False)[0], 401)
        _, page = get("/operator/history?kind=inventory_change")
        link = unescape(re.search(r'<a href="([^"]+)">Details</a>', page).group(1))
        self.assertEqual(get(link, False)[0], 401)
        status, detail_page = get(link)
        self.assertEqual(status, 200)
        self.assertIn("previous_observed_at", detail_page)
        self.assertNotIn("secret-value", detail_page)
        status, trace = get("/operator/history/trace")
        self.assertEqual(status, 200)
        self.assertIn("not configured", trace)
        self.assertIn("not current live state", trace)

    def test_out_of_order_resolution_does_not_close_newer_open_incident(self):
        older = (self.now - timedelta(minutes=5)).isoformat()
        newer = self.now.isoformat()
        rows = history.external({"route": "typed", "source_format": "kuma", "events": [
            {"check_id": "id", "name": "dns", "family": "availability", "state": "down",
             "received_at": newer, "observed_at": newer, "observed_at_basis": "source", "sequence": 1, "receipt_id": "r1"},
            {"check_id": "id", "name": "dns", "family": "availability", "state": "up",
             "received_at": newer, "observed_at": older, "observed_at_basis": "source", "sequence": 2, "receipt_id": "r2"},
            {"check_id": "ci", "name": "build", "family": "build", "state": "failure",
             "received_at": newer, "sequence": 3, "receipt_id": "r3"}]})
        self.store.save_events(rows)
        items, _ = incidents(self.store)
        self.assertEqual({row["state"] for row in items}, {"open-in-retained-history", "resolution-before-opening"})
        self.assertTrue(all(row["seconds"] is None for row in items))

    def test_incident_projection_from_real_normalized_mcp_and_retention(self):
        inbox = Inbox(self.folder / "inbox.sqlite")
        inbox.initialize()
        cfg = self.folder / "webhook.json"
        cfg.write_text(json.dumps({"inbox": str(inbox.path), "routes": {"kuma": {}, "grafana": {}}}))
        cfg.chmod(0o600)
        for ident, state in ((1, 0), (1, 0), (1, 1), (2, 1)):
            inbox.append("kuma", None, json.dumps({"monitor": {"id": ident, "name": "DNS", "password": "private-value"},
                                                  "heartbeat": {"status": state}}).encode())
        start = (self.now - timedelta(minutes=5)).isoformat()
        end = self.now.isoformat()
        for state, fingerprint in (("firing", "high-cpu"), ("resolved", "high-cpu"), ("firing", "high-ram")):
            alert = {"fingerprint": fingerprint, "startsAt": start, "status": state,
                     "labels": {"alertname": fingerprint}, "annotations": {"summary": "private-value"}}
            if state == "resolved":
                alert["endsAt"] = end
            inbox.append("grafana", None, json.dumps({"orgId": 2, "alerts": [alert]}).encode())
        env = {CONFIG: str(cfg)}
        with patch.dict(os.environ, env):
            result = cycle(self.store, environ=env, routes=[("kuma", "kuma"), ("grafana", "grafana")])
            self.assertEqual(result["inserted"], 7)
        data, missing = incidents(self.store)
        self.assertEqual(missing, 0)
        self.assertEqual(len(data), 4)
        availability = [x for x in data if x["kind"] == "availability"]
        self.assertEqual({x["state"] for x in availability}, {"closed", "resolution-without-retained-opening"})
        closed = next(x for x in availability if x["state"] == "closed")
        self.assertEqual(closed["repeat_notifications"], 1)
        unresolved = next(x for x in availability if x["state"] != "closed")
        self.assertIsNone(unresolved["start"])
        self.assertIsNone(unresolved["seconds"])
        alert = next(x for x in data if x["kind"] == "alert" and x["state"] == "closed")
        self.assertEqual(alert["seconds"], 300)
        self.assertTrue(any(x["state"] == "open-in-retained-history" for x in data))
        self.assertNotIn("private-value", repr(data))
        old = history.external({"route": "old", "source_format": "kuma", "events": [
            {"check_id": "a", "name": "old", "state": "down",
             "received_at": (self.now - timedelta(days=95)).isoformat(), "receipt_id": "old", "sequence": 1}]})
        self.store.save_events(old)
        self.assertIsNotNone(self.store.event_detail(old[0]["source"], old[0]["_key"]))
        self.store.maintain(now=self.now)
        self.assertIsNone(self.store.event_detail(old[0]["source"], old[0]["_key"]))
        self.assertNotIn("webhook:old", {x["source"] for x in incidents(self.store)[0]})
