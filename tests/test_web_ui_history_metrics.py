"""Existing manual producer result capture and retained measurement view."""
from datetime import datetime, timedelta, timezone
from html import unescape
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from io import StringIO
import json
import os
from pathlib import Path
import re
from socketserver import UnixStreamServer
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import proxmox_admin
from homelab_commander.history_metrics import points, series
from homelab_commander.history_store import DB_ENV, Store
from homelab_commander.server import Server
from homelab_commander.targets import target_tool
from homelab_commander.tools import REGISTRY
from homelab_commander.web_ui import OperatorAuth, make_server


def events(operation, params):
    return [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                  "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "operation_query", "arguments": {"operation": operation, "parameters": params}}}]


class MetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = Store(self.folder / "history.sqlite")

    def test_actual_docker_manual_stdio_capture_zero_missing_no_extra_calls(self):
        ident = "a" * 64
        requests = []
        sample_count = [0]
        socket_path = self.folder / "docker.sock"
        class DockerHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                requests.append(self.path)
                if self.path == "/containers/fixture/json":
                    body = {"Id": ident, "Name": "/fixture", "State": {"Status": "running", "Running": True}}
                elif self.path == f"/containers/{ident}/stats?stream=false&one-shot=true":
                    sample_count[0] += 1
                    body = {"id": ident if sample_count[0] != 2 else "b" * 64,
                            "cpu_stats": {"cpu_usage": {"total_usage": 75}},
                            "memory_stats": {"usage": 0, "limit": 256}, "ignored": "private-value"}
                else:
                    self.send_error(404)
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
        daemon = UnixStreamServer(str(socket_path), DockerHandler)
        thread = threading.Thread(target=daemon.serve_forever)
        thread.start()
        self.addCleanup(daemon.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(daemon.shutdown)
        config = self.folder / "docker.json"
        config.write_text(json.dumps({"lab-a": {"socket": str(socket_path)}}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env.update({"HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG": str(config), DB_ENV: str(self.store.path)})
        cmd = [sys.executable, "-m", "homelab_commander.server"]
        request = events("docker.docker_stats_container", {"container": "fixture"})
        request.append({**request[-1], "id": 3})
        run = subprocess.run(cmd, env=env, input="".join(json.dumps(r)+"\n" for r in request),
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        responses = {r["id"]: r for line in run.stdout.splitlines() if (r := json.loads(line)).get("id") is not None}
        self.assertFalse(responses[2]["result"]["isError"], responses)
        self.assertTrue(responses[3]["result"]["isError"])
        self.assertEqual(requests, ["/containers/fixture/json", f"/containers/{ident}/stats?stream=false&one-shot=true"] * 2)
        data, _ = series(self.store)
        self.assertEqual({r["metric"] for r in data}, {"cpu_total_ns", "memory_usage_bytes", "memory_limit_bytes"})
        self.assertTrue(all(r["target"] == "lab-a/container/" + ident for r in data))
        selected = {"source": "docker", "target": "lab-a/container/" + ident, "metric": "memory_usage_bytes", "unit": "bytes"}
        values, cursor = points(self.store, selected)
        self.assertIsNone(cursor)
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]["average"], 0)
        self.assertNotIn("private-value", repr(data))
        # Optional storage failure cannot turn a successful provider read into
        # a failure or trigger another provider request.
        env[DB_ENV] = str(self.folder / "absent-parent" / "history.sqlite")
        run = subprocess.run(cmd, env=env, input="".join(json.dumps(r)+"\n" for r in request[:3]),
                             text=True, capture_output=True, timeout=30)
        response = json.loads(run.stdout.splitlines()[-1])
        self.assertFalse(response["result"]["isError"], run.stderr)
        self.assertEqual(sample_count[0], 3)

    def test_proxmox_manual_read_named_target_guest_id_stable_and_omissions(self):
        tool = target_tool(REGISTRY["proxmox_guest_usage"], "proxmox", {"lab-pve": {"url": "https://fixture.invalid"}})
        registry = {tool.name: tool}
        server = Server(None, "fixture", registry=registry, audit=StringIO(), local_tools=frozenset(registry))
        args = {"node": "lab", "kind": "vm", "vmid": 101}
        provider = {"status": "running", "cpu": .25, "mem": True, "disk": -1, "uptime": 0,
                    "netin": 35, "password": "discard"}
        with patch.dict(os.environ, {DB_ENV: str(self.store.path)}), patch.object(proxmox_admin, "_api", return_value=provider) as api:
            request = events("proxmox.proxmox_guest_usage", args)
            for msg in request:
                response = server.handle(msg)
            self.assertFalse(response["result"]["isError"], response)
            response = server.handle({**request[-1], "id": 3, "params": {**request[-1]["params"], "arguments": {
                "operation": "proxmox.proxmox_guest_usage", "parameters": {**args, "node": "migrated"}}}})
            self.assertFalse(response["result"]["isError"])
            self.assertEqual([call.args[0] for call in api.call_args_list],
                             ["/nodes/lab/qemu/101/status/current", "/nodes/migrated/qemu/101/status/current"])
        data, _ = series(self.store)
        self.assertEqual({r["metric"] for r in data}, {"cpu_fraction", "uptime_seconds", "network_received_bytes"})
        self.assertTrue(all(r["target"] == "lab-pve/vm/101" for r in data))
        values, _ = points(self.store, {"source": "proxmox", "target": "lab-pve/vm/101", "metric": "uptime_seconds", "unit": "s"})
        self.assertEqual([r["average"] for r in values], [0, 0])

    def test_read_only_graph_selection_pagination_gaps_and_rollups(self):
        now = datetime.now(timezone.utc)
        samples = [("docker", "local/container/id", "memory_usage_bytes", "bytes", str(i),
                    (now - timedelta(minutes=i*7)).isoformat(), i) for i in range(205)]
        self.store.save_measurements(samples)
        # Another series has a complete older five-minute aggregate with range.
        old = now.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=4)
        self.store.save_measurements([("docker", "local/container/id", "pids_current", "count", "a", old.isoformat(), 2),
                                      ("docker", "local/container/id", "pids_current", "count", "b", (old+timedelta(minutes=1)).isoformat(), 4)])
        self.store.maintain(now=now)
        before = self.store.path.stat().st_mtime_ns
        token = self.folder / "operator"; token.write_text("test-operator-key")
        def no_read(args):
            raise AssertionError("Measurement GET must not request telemetry")
        web = make_server("127.0.0.1", 0, {"operations": []}, read=no_read,
                          operator=OperatorAuth(token), history_store_path=self.store.path)
        thread = threading.Thread(target=web.serve_forever)
        thread.start()
        self.addCleanup(web.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(web.shutdown)
        def get(uri, auth=True):
            conn = HTTPConnection("127.0.0.1", web.server_port, timeout=5)
            try:
                conn.request("GET", uri, headers={"Authorization": "Bearer test-operator-key"} if auth else {})
                r = conn.getresponse(); return r.status, r.read().decode()
            finally:
                conn.close()
        route = "/operator/history/measurements"
        self.assertEqual(get(route, False)[0], 401)
        _, listing = get(route)
        self.assertIn("memory_usage_bytes", listing)
        selected = {"source": "docker", "target": "local/container/id", "metric": "memory_usage_bytes", "unit": "bytes"}
        status, page = get(route + "?" + urlencode(selected))
        self.assertEqual(status, 200)
        self.assertEqual(page.count("<circle cx="), 200)
        self.assertNotIn("<polyline", page)
        self.assertIn("Missing intervals are unmeasured", page)
        self.assertIn("Last recorded read", page)
        link = unescape(re.search(r'<a href="([^"]+)">Older measurements</a>', page).group(1))
        status, last = get(link)
        self.assertEqual(status, 200)
        self.assertEqual(last.count("<circle cx="), 5)
        self.assertNotIn("Older measurements", last)
        _, aggregate = get(route+"?"+urlencode({**selected, "metric": "pids_current", "unit": "count"}))
        self.assertEqual(aggregate.count("<circle cx="), 1)
        self.assertEqual(aggregate.count("<line"), 1)
        self.assertIn("samples: 2", aggregate)
        _, absent = get(route + "?" + urlencode({**selected, "since": (now + timedelta(days=1)).isoformat()}))
        self.assertIn("No retained readings in this window", absent)
        self.assertNotIn("<circle cx=", absent)
        self.assertEqual(get(route+"?since=today")[0], 400)
        self.assertEqual(self.store.path.stat().st_mtime_ns, before)
