"""Run real MCP stdio and Docker's Unix HTTP transport against a local fixture."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
from socketserver import UnixStreamServer
import subprocess
import sys
import tempfile
import threading
import unittest

ID = "a" * 64
EXEC_ID = "b" * 64


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        state = "running" if self.server.running else "exited"
        if self.path == "/containers/json?all=1":
            self._json([{"Id": ID, "Names": ["/fixture"], "State": state}])
        elif self.path in ("/containers/fixture/json", f"/containers/{ID}/json"):
            self._json({"Id": ID, "Name": "/fixture", "State": {"Status": state, "Running": self.server.running}})
        elif self.path == f"/exec/{EXEC_ID}/json":
            self._json({"ID": EXEC_ID, "ContainerID": ID, "Running": False, "ExitCode": 7})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == f"/containers/{ID}/exec":
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.exec_argv = body["Cmd"]
            self._json({"Id": EXEC_ID}, status=201)
            return
        if self.path == f"/exec/{EXEC_ID}/start":
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.exec_starts += 1
            payload = b"fixture\n"
            frame = b"\x01\0\0\0" + len(payload).to_bytes(4, "big") + payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            self.wfile.write(frame)
            return
        if self.path != f"/containers/{ID}/start":
            self.send_error(404)
            return
        self.server.running = True
        self.send_response(204)
        self.end_headers()


class DockerStdioTest(unittest.TestCase):
    def test_proxmox_and_docker_list_together_and_docker_start_roundtrip(self):
        with tempfile.TemporaryDirectory() as work:
            socket = str(Path(work) / "engine.sock")
            try:
                listener = UnixStreamServer(socket, Handler)
            except PermissionError:
                if os.environ.get("COMMANDER_SKIP_SOCKET_SMOKE") != "1":
                    raise
                self.skipTest("environment does not allow Unix sockets; joint stdio fixture still runs")
            with listener as server:
                server.running = False
                server.exec_argv = None
                server.exec_starts = 0
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
                    env["HOMELAB_COMMANDER_DOCKER_SOCKET"] = socket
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
                            "arguments": {"operation": "docker.docker_exec_container",
                                          "parameters": {"container": "fixture", "argv": ["wrong route"]}}}},
                        {"id": 6, "method": "tools/call", "params": {"name": "operation_execute",
                            "arguments": {"operation": "docker.docker_exec_container",
                                          "parameters": {"container": "fixture",
                                                         "argv": ["fixture-program", "a; b", ""]}}}},

                    ]
                    run = subprocess.run(
                        [sys.executable, "-B", "-m", "homelab_commander.server"],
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
        self.assertEqual(operations["docker.docker_exec_container"], "operation_execute")
        self.assertTrue(results[5]["isError"])
        outcome = json.loads(results[6]["content"][0]["text"])
        self.assertEqual((outcome["exit_code"], outcome["stdout"], outcome["stderr"]),
                         (7, "fixture\n", ""))
        self.assertEqual(server.exec_argv, ["fixture-program", "a; b", ""])
        self.assertEqual(server.exec_starts, 1)
