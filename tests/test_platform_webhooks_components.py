"""Actual durable Audit and History failures reach the normal HTTP delivery path."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from homelab_commander.audit import FileSink
from homelab_commander.policy import parse_policy
from homelab_commander.server import Server
from homelab_commander.tools import Tool
from homelab_commander.platform_webhooks import from_env

ROOT = Path(__file__).resolve().parents[1]
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "component-test", "version": "1"}}
POLICY = parse_policy({"version": 1, "identities": {"alice": {"tools": ["commander_info"]}}})
REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
    "name": "operation_query", "arguments": {"operation": "core.commander_info", "parameters": {}}}}


class PlatformComponentEvents(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.received = []
        events = self.received
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                events.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
            def log_message(self, *_):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        config = self.root / "protected.json"
        config.write_text(json.dumps({"destinations": {"sink": {
            "url": f"http://127.0.0.1:{self.httpd.server_port}/sink",
            "events": ["platform.incident", "platform.resolved"]}}}))
        config.chmod(0o600)
        self.env = {
            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE": str(self.root / "outbox.sqlite"),
            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG": str(config),
            "PYTHONPATH": str(ROOT / "src"),
        }

    def deliver(self):
        box = from_env(self.env)
        for _ in range(20):
            if not box.deliver_one():
                break
        else:
            self.fail("unexpected repeated deliveries")

    def verify_pairs(self, count, scope):
        self.deliver()
        self.assertEqual(len(self.received), 2 * count)
        pairs = {}
        for event in self.received:
            self.assertEqual(event["data"]["scope"], scope)
            identity = event["data"]["incident_id"]
            pairs.setdefault(identity, []).append(event["event_type"])
            # No local path, raw logs, actor, or private details enter the event payload.
            self.assertNotIn(str(self.root), json.dumps(event))
        self.assertEqual(len(pairs), count)
        for kinds in pairs.values():
            self.assertCountEqual(kinds, ["platform.incident", "platform.resolved"])
        self.deliver()
        self.assertEqual(len(self.received), 2 * count)

    def test_real_audit_sink_failure_and_confirmed_write_recovery(self):
        path = self.root / "audit.jsonl"
        env = {**self.env, "HOMELAB_COMMANDER_AUDIT_FILE": str(path)}
        calls = []
        tool = Tool("commander_info", "diagnostic", {"type": "object"},
                    lambda a: calls.append(a) or "ran")
        with patch.dict(os.environ, env, clear=True):
            sink = FileSink(str(path))
            server = Server(POLICY, "alice", registry={"commander_info": tool}, audit=sink)
            server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": INIT})
            server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
            # Normal durable writes must not allocate an outgoing DB or enter its write path.
            self.assertFalse(server.handle(REQUEST)["result"]["isError"])
            self.assertFalse(Path(self.env["HOMELAB_COMMANDER_WEBHOOK_OUTPUT_STATE"]).exists())
            calls.clear()
            # Closed real sink fails the existing admission audit before any handler runs.
            sink.close()
            self.assertTrue(server.handle(REQUEST)["result"]["isError"])
            self.assertTrue(server.handle(REQUEST)["result"]["isError"])
            self.assertEqual(calls, [])
            self.deliver()
            self.assertEqual(len(self.received), 1)
            self.assertEqual(self.received[0]["event_type"], "platform.incident")
            # Open same configured audit target through its real durable file sink.
            server.audit = FileSink(str(path))
            try:
                self.assertFalse(server.handle(REQUEST)["result"]["isError"])
                self.assertFalse(server.handle(REQUEST)["result"]["isError"])
                self.assertEqual(len(calls), 2)
                self.assertTrue(path.read_text().strip())
            finally:
                server.audit.close()
        self.verify_pairs(1, "audit")

    def run_history(self, db, audit=None):
        command = [sys.executable, "-m", "homelab_commander.history_worker",
                   "--db", str(db), "--once"]
        if audit is not None:
            command.extend(["--audit", str(audit)])
        return subprocess.run(command, env=self.env, cwd=ROOT, capture_output=True, text=True, timeout=30)

    def test_history_process_failure_and_confirmed_collection_recovery(self):
        db = self.root / "history.sqlite"
        # SQLite cannot open a directory as its database; exercise real worker CLI, not a mock.
        db.mkdir()
        for _ in range(2):
            failed = self.run_history(db)
            self.assertEqual(failed.returncode, 2, failed.stderr + failed.stdout)
            self.assertIn("error", json.loads(failed.stdout))
        self.deliver()
        self.assertEqual(len(self.received), 1)
        db.rmdir()
        for _ in range(2):
            recovered = self.run_history(db)
            self.assertEqual(recovered.returncode, 0, recovered.stderr + recovered.stdout)
        self.verify_pairs(1, "history")

        # A configured collection source can also be unavailable even with working storage.
        missing = self.root / "source.jsonl"
        for _ in range(2):
            failed = self.run_history(db, missing)
            self.assertEqual(failed.returncode, 2, failed.stderr + failed.stdout)
        sink = FileSink(str(missing))
        sink.emit({"event": "tools/call", "identity": "alice", "tool": "commander_info", "outcome": "ok"})
        sink.close()
        for _ in range(2):
            recovered = self.run_history(db, missing)
            self.assertEqual(recovered.returncode, 0, recovered.stderr + recovered.stdout)
        self.verify_pairs(2, "history")


if __name__ == "__main__":
    unittest.main()
