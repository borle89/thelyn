"""History projections and the actual operator HTTP endpoint."""
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from homelab_commander import history
from homelab_commander.web_ui import OperatorAuth, make_server


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        token = path / "token"
        token.write_text("test-operator-key")
        audit = path / "audit.jsonl"
        now = datetime.now(timezone.utc).isoformat()
        self.now = now
        rows = [dict(v=1, ts=now, event="tools/call", identity="operator",
                     tool="operation_query", outcome="ok", target="target-a", args={"secret": "not-visible"}),
                dict(v=1, ts=now, event="tools/call", identity="<test>", tool="operation_execute",
                     outcome="approval-consumed")]
        audit.write_text("\n".join(json.dumps(row) for row in rows) + "\n{")
        self.calls = []
        def read(args):
            self.calls.append(args)
            op = args["operation"]
            if op == "host-agent.observation_events":
                return {"events": [{"observed_at": now, "unit": "dbus.service", "state": "running"}]}
            if op == "monitoring.events":
                return {"source_format": "grafana", "route": "monitor", "events": [
                    {"received_at": now, "name": "<Alert>", "check_id": "id", "state": "firing",
                     "target": "actual-target", "observed_at": now,
                     "actor": "invented-actor", "secret": "not-visible"}], "next_after": None}
            raise AssertionError("Unexpected operation")
        entries = [dict(id=op, module=op.split(".")[0], tool="operation_query", web_read=True, read_only=True)
                   for op in ("host-agent.observation_events", "monitoring.events")]
        server = make_server("127.0.0.1", 0, {"operations": entries}, read=read,
                             operator=OperatorAuth(token), audit_path=audit)
        self.server = server
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)

    def call(self, uri, auth=True):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request("GET", uri, headers={"Authorization": "Bearer test-operator-key"} if auth else {})
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def test_unified_history_filters_and_provenance(self):
        self.assertEqual(self.call("/operator/history", auth=False)[0], 401)
        status, page = self.call("/operator/history?agent=test&route=monitor&format=grafana")
        self.assertEqual(status, 200)
        for text in ("approval-consumed", "dbus.service", "&lt;Alert&gt;", "webhook:monitor", "agent:test",
                     "operation_query", "target-a", "actual-target"):
            self.assertIn(text, page)
        self.assertNotIn("not-visible", page)
        self.assertNotIn("invented-actor", page)
        self.assertEqual(len(self.calls), 2)
        status, page = self.call("/operator/history?agent=test&route=monitor&actor=operator")
        self.assertEqual(status, 200)
        self.assertNotIn("dbus.service", page)
        self.assertNotIn("&lt;Alert&gt;", page)
        self.assertIn("operation_query", page)

    def test_default_bounded_view_collects_configured_sources(self):
        from unittest.mock import patch
        with patch("homelab_commander.history_worker.discover",return_value=(
                    ["test"],[("monitor","grafana")],None,{})):
            status,page=self.call("/operator/history")
        self.assertEqual(status,200)
        for event in ("approval-consumed","dbus.service","&lt;Alert&gt;","operation_query"):
            self.assertIn(event,page)
        self.assertIn('<option value="" selected>All events</option>',page)
        self.assertEqual(len(self.calls),2)

    def test_bad_filter(self):
        self.assertEqual(self.call("/operator/history?since=today")[0], 400)
        self.assertEqual(self.call("/operator/history?actor=a&actor=b")[0], 400)

    def test_time_horizon_does_not_remove_retained_records(self):
        now = datetime(2026, 12, 22, tzinfo=timezone.utc)
        record = history.record("2026-03-03T00:00:00Z", "commander", "audit", None, None, "tool", "ok")
        self.assertEqual(history.select([record], {}, now=now)[0], [])
        self.assertEqual(history.select([record], {"since": "2026-01-01T00:00:00Z"}, now=now)[0], [record])

    def test_external_actor_absent(self):
        projected = history.external({"route": "r", "source_format": "grafana", "events": [
            {"received_at": self.now, "name": "server", "state": "resolved", "actor": "external"}]})
        self.assertIsNone(projected[0]["actor"])
        self.assertEqual(projected[0]["outcome"], "resolved")
        self.assertIsNone(projected[0]["target"])
        self.assertEqual(projected[0]["event"], "server")
