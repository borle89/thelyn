"""Exercise Commander operational pages through their native HTTP server."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from homelab_commander.web_ui import OperatorAuth, make_server


class OperatorPagesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        token = d / "credential"
        token.write_text("test-operator-key", encoding="ascii")
        audit = d / "events.jsonl"
        common = dict(v=1, ts="2026-12-18T19:00:00Z", event="tools/call",
                      tool="example", params={"secret": "not-for-ui"})
        audit.write_text("\n".join((
            json.dumps(dict(common, identity="<x>", outcome="ok")),
            "{",
            json.dumps(dict(common, identity="operator", outcome="approval-consumed",
                            grant="not-for-ui")),
            json.dumps(dict(common, identity="operator", outcome="approval-denied")),
            '{"v":1,"ts":"partial-not-for-ui"',
        )), encoding="utf-8")
        self.read_calls = []

        def read(args):
            self.read_calls.append(args)
            return {"sources": [{"source": "docker", "target": "known-target", "status": "complete",
                                 "items": [{"id": "mcp", "name": "Commander", "state": "running"},
                                           {"id": "site", "name": "Paperless", "state": "exited"}]}]}

        self.server = make_server("127.0.0.1", 0, {"operations": [
            {"id": "infrascan.snapshot", "module": "infrascan", "tool": "operation_query",
             "read_only": True, "web_read": True},
        ]}, read=read, operator=OperatorAuth(token), audit_path=audit)
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, *, operator=False, headers=None):
        auth = {"Authorization": "Bearer test-operator-key"} if operator else {}
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            conn.request(method, path, headers={**auth, **(headers or {})})
            resp = conn.getresponse()
            return resp.status, resp.read().decode()
        finally:
            conn.close()

    def test_operator_history_routes_guard_access_and_project_fields(self):
        status, overview = self.call("GET", "/")
        self.assertEqual(status, 200)
        for link in ("/inventory", "/operator/mcp-settings", "/operator/approvals"):
            self.assertIn(f'href="{link}"', overview)
        status, settings = self.call("GET", "/operator/mcp-settings", operator=True)
        self.assertEqual(status, 200)
        self.assertIn('href="/operator/audit"', settings)
        self.assertIn('href="/operator/history"', settings)
        self.assertNotIn('href="/operator/approvals">Approvals', settings)
        for page in ("/operator/audit", "/operator/approvals"):
            self.assertEqual(self.call("GET", page)[0], 401)
            self.assertEqual(self.call("GET", page, headers={"Authorization": "Bearer catalog"})[0], 401)
            self.assertEqual(self.call("POST", page, operator=True)[0], 405)
        status, audit = self.call("GET", "/operator/audit", operator=True)
        self.assertEqual(status, 200)
        self.assertIn("&lt;x&gt;", audit)
        self.assertIn("approval-consumed", audit)
        self.assertNotIn("not-for-ui", audit)
        status, history = self.call("GET", "/operator/approvals", operator=True)
        self.assertEqual(status, 200)
        self.assertIn("Approval consumed", history)
        self.assertIn("Not approved", history)
        self.assertNotIn("&lt;x&gt;", history)
        self.assertNotIn("not-for-ui", history)

    def test_inventory_query_filters_projected_snapshot(self):
        status, body = self.call("GET", "/inventory?q=pApErLeSs")
        self.assertEqual(status, 200)
        self.assertIn("Paperless", body)
        self.assertNotIn(">Commander ·", body)
        self.assertIn("1 of 2 entries", body)
        self.assertEqual(self.read_calls, [{"operation": "infrascan.snapshot", "parameters": {}}])
        self.assertEqual(self.call("GET", "/inventory?q=x&q=y")[0], 400)
        self.assertEqual(self.call("GET", "/inventory?target=x")[0], 400)
