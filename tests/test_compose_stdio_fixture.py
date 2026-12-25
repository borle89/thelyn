"""Commander stdio + Compose HTTP protocol; only the Docker Unix connect is replaced."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

A, B, OTHER, ONEOFF = (letter * 64 for letter in "abcd")
PREFIX = "com.docker.compose."
BRIDGE = """
import os, socket
from homelab_commander.docker import UnixHTTPConnection
UnixHTTPConnection.connect = lambda self: setattr(self, 'sock', socket.create_connection(
    ('127.0.0.1', int(os.environ['COMMANDER_FIXTURE_TCP_PORT'])), self.timeout))
from homelab_commander.server import main
raise SystemExit(main())
"""


class ComposeStdioFixture(unittest.TestCase):
    def test_exact_service_detail_and_restart(self):
        requests = []
        states = {A: "exited", B: "running"}

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parts = urlsplit(self.path)
                requests.append(("GET", parts.path))
                if parts.path == "/containers/json":
                    query = parse_qs(parts.query)
                    if query.get("all") != ["1"] or json.loads(query["filters"][0]) != {"label": [PREFIX + "project=fixture"]}:
                        self.send_error(400)
                        return
                    def item(cid, project, oneoff, state):
                        return {"Id": cid, "State": state,
                                "Labels": {PREFIX + "project": project, PREFIX + "service": "web",
                                           PREFIX + "oneoff": oneoff, "secret": "unrequested"}}
                    return self.reply([item(OTHER, "other", "False", "running"), item(B, "fixture", "False", states[B]),
                                       item(ONEOFF, "fixture", "True", "running"), item(A, "fixture", "false", states[A])])
                for index, (cid, state) in enumerate(states.items()):
                    if parts.path == f"/containers/{cid}/json":
                        return self.reply({"Id": cid, "Name": f"/web{index}",
                                           "State": {"Status": state, "Running": state == "running"}})
                self.send_error(404)

            def do_POST(self):
                requests.append(("POST", self.path))
                for cid in states:
                    if self.path == f"/containers/{cid}/restart?t=10":
                        states[cid] = "running"
                        self.send_response(204)
                        self.end_headers()
                        return
                self.send_error(404)

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            runner = threading.Thread(target=server.serve_forever)
            runner.start()
            try:
                env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
                env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                           HOMELAB_COMMANDER_DOCKER_SOCKET="/fixture/not-real.sock",
                           HOMELAB_COMMANDER_COMPOSE_PROJECT="fixture",
                           COMMANDER_FIXTURE_TCP_PORT=str(server.server_port))
                def call(idx, route, operation, service):
                    return {"id": idx, "method": "tools/call",
                            "params": {"name": route, "arguments": {
                                "operation": operation, "parameters": {"service": service}}}}
                messages = [
                    {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                "clientInfo": {"name": "fixture", "version": "1"}}},
                    {"method": "notifications/initialized"},
                    {"id": 2, "method": "tools/list"},
                    {"id": 7, "method": "tools/call", "params": {"name": "operation_discover",
                                                                 "arguments": {"module": "compose"}}},
                    call(3, "operation_query", "compose.compose_service_detail", "web"),
                    call(4, "operation_execute", "compose.compose_restart_service", "../other"),
                    call(5, "operation_execute", "compose.compose_restart_service", "web"),
                    call(6, "operation_query", "compose.compose_service_detail", "web"),
                ]
                run = subprocess.run([sys.executable, "-B", "-c", BRIDGE], cwd=work, env=env, text=True,
                                     capture_output=True, timeout=15, input="".join(
                                         json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages))
            finally:
                server.shutdown()
                runner.join()
        self.assertEqual(run.returncode, 0)
        self.assertNotIn("unrequested", run.stdout + run.stderr)
        results = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
        schema = {row["name"]: row for row in results[2]["tools"]}
        discovered = json.loads(results[7]["content"][0]["text"])["operations"]
        operations = {item["id"]: item["tool"] for item in discovered}
        self.assertEqual(operations["compose.compose_service_detail"], "operation_query")
        self.assertEqual(operations["compose.compose_restart_service"], "operation_execute")
        self.assertIs(schema["operation_query"]["annotations"]["readOnlyHint"], True)
        self.assertIs(schema["operation_execute"]["annotations"]["readOnlyHint"], False)
        self.assertIs(results[4]["isError"], True)
        def output(idx):
            self.assertIs(results[idx]["isError"], False)
            return json.loads(results[idx]["content"][0]["text"])
        self.assertEqual(output(3), {"service": "web", "replicas": 2, "running": 1,
                                     "containers": [{"id": A, "state": "exited"}, {"id": B, "state": "running"}]})
        self.assertEqual(output(5), {"service": "web", "containers": 2, "running": True})
        self.assertEqual(output(6)["running"], 2)
        self.assertEqual(requests, [("GET", "/containers/json")] * 2 +
                         [("POST", f"/containers/{cid}/restart?t=10") for cid in (A, B)] +
                         [("GET", "/containers/json"), ("GET", f"/containers/{A}/json"),
                          ("GET", f"/containers/{B}/json"), ("GET", "/containers/json")])
