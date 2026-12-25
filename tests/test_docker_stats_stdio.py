"""Run real MCP stdio and Docker HTTP framing against a local loopback fixture; Unix socket connect is substituted."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ID = "a" * 64


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        state = "running" if self.server.running else "exited"
        if self.path == "/containers/json?all=1":
            self._json([{"Id": ID, "Names": ["/fixture"], "State": state}])
        elif self.path in ("/containers/fixture/json", f"/containers/{ID}/json"):
            self._json({"Id": ID, "Name": "/fixture", "State": {"Status": state, "Running": self.server.running}})
        elif self.path == f"/containers/{ID}/stats?stream=false&one-shot=true":
            self.server.sample_count += 1
            self._json({"id": ID if self.server.sample_count == 1 else "b" * 64,
                        "cpu_stats": {"cpu_usage": {"total_usage": 75}},
                        "memory_stats": {"usage": 0, "limit": 256}, "pids_stats": {"current": 3},
                        "ignored": "fixture-sensitive"})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != f"/containers/{ID}/start":
            self.send_error(404)
            return
        self.server.running = True
        self.send_response(204)
        self.end_headers()


class DockerStdioTest(unittest.TestCase):
    def test_proxmox_and_docker_list_together_and_docker_start_roundtrip(self):
        with tempfile.TemporaryDirectory() as work:
            listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            with listener as server:
                server.running = False
                server.sample_count = 0
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
                    env["HOMELAB_COMMANDER_FIXTURE_TCP_PORT"] = str(server.server_port)
                    env["HOMELAB_COMMANDER_DOCKER_SOCKET"] = "/fixture/not-a-real-engine.sock"
                    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
                    events = [
                        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                            "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
                        {"method": "notifications/initialized"},
                        {"id": 2, "method": "tools/list"},
                        {"id": 7, "method": "tools/call", "params": {"name": "operation_discover"}},
                        {"id": 3, "method": "tools/call", "params": {"name": "operation_query",
                            "arguments": {"operation": "docker.docker_list_containers", "parameters": {}}}},
                        {"id": 4, "method": "tools/call", "params": {"name": "operation_execute",
                            "arguments": {"operation": "docker.docker_start_container",
                                          "parameters": {"container": "fixture"}}}},
                        {"id": 5, "method": "tools/call", "params": {"name": "operation_query",
                            "arguments": {"operation": "docker.docker_stats_container",
                                          "parameters": {"container": "fixture"}}}},
                        {"id": 6, "method": "tools/call", "params": {"name": "operation_query",
                            "arguments": {"operation": "docker.docker_stats_container",
                                          "parameters": {"container": "fixture"}}}},
                    ]
                    run = subprocess.run(
                        [sys.executable, "-B", "-c", (
                            "import os,socket;"
                            "from homelab_commander.docker import UnixHTTPConnection;"
                            "UnixHTTPConnection.connect=lambda self: setattr(self,'sock',"
                            "socket.create_connection(('127.0.0.1',"
                            "int(os.environ['HOMELAB_COMMANDER_FIXTURE_TCP_PORT'])),self.timeout));"
                            "from homelab_commander.server import main;"
                            "raise SystemExit(main())"
                        )],
                        cwd=work, env=env, text=True, capture_output=True, timeout=15,
                        input="".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in events),
                    )
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual(run.returncode, 0, run.stderr)
        results = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
        names = {entry["name"] for entry in results[2]["tools"]}
        self.assertEqual(names, {"operation_discover", "operation_query", "operation_execute",
                                 "operation_job", "operation_transfer", "operation_configure"})
        discovered = json.loads(results[7]["content"][0]["text"])["operations"]
        operations = {entry["id"]: entry["tool"] for entry in discovered}
        self.assertEqual(operations["docker.docker_start_container"], "operation_execute")
        self.assertEqual(operations["core.commander_owned_files"], "operation_query")
        self.assertEqual(json.loads(results[3]["content"][0]["text"])[0]["state"], "exited")
        self.assertTrue(json.loads(results[4]["content"][0]["text"])["running"])
        self.assertNotIn("proxmox.proxmox_guest_power", operations)
        self.assertEqual(operations["docker.docker_stats_container"], "operation_query")
        self.assertEqual(json.loads(results[5]["content"][0]["text"]),
                         {"id": ID, "cpu_total_ns": 75, "memory_usage_bytes": 0,
                          "memory_limit_bytes": 256, "pids_current": 3})
        self.assertIs(results[5]["isError"], False)
        self.assertIs(results[6]["isError"], True)
        self.assertNotIn("fixture-sensitive", run.stdout + run.stderr)
