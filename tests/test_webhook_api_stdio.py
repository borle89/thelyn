"""The production stdio entrypoint sends both configured REST and webhook requests."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


class ApiWiring(unittest.TestCase):
    def test_generic_rest_and_outgoing_webhook_share_one_registry(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                seen.append(("GET", self.path))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ready":true}')

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                seen.append(("POST", self.path, json.loads(self.rfile.read(size))))
                self.send_response(202)
                self.end_headers()

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            rest, outgoing = (Path(work) / name for name in ("rest.json", "outgoing.json"))
            rest.write_text(json.dumps({"local-service": {"url": base, "resources": {
                "status": {"method": "GET", "path": "/status", "query": ["mode"]}}}}))
            outgoing.write_text(json.dumps({"destinations": {"test": {"url": base + "/event"}}}))
            outgoing.chmod(0o600)
            frames = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                            "clientInfo": {"name": "tests", "version": "1"}}},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/call", "params": {"name": "operation_discover", "arguments": {}}},
                {"id": 3, "method": "tools/call", "params": {"name": "operation_query", "arguments": {
                    "operation": "local-service.status", "parameters": {"query": {"mode": "read only"}}}}},
                {"id": 4, "method": "tools/call", "params": {"name": "operation_execute", "arguments": {
                    "operation": "webhook-out.send",
                    "parameters": {"destination": "test", "payload": {"type": "sample"}}}}},
            ]
            try:
                completed = subprocess.run(
                    [sys.executable, "-m", "homelab_commander.server"], check=True, timeout=15, text=True,
                    input="\n".join(json.dumps({"jsonrpc": "2.0", **frame}) for frame in frames) + "\n",
                    capture_output=True, env={**os.environ,
                        "HOMELAB_COMMANDER_REST_CONFIG": str(rest),
                        "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG": str(outgoing)},
                )
            finally:
                srv.shutdown()
                t.join(timeout=3)
            responses = {r["id"]: r["result"] for r in map(json.loads, completed.stdout.splitlines())}
            data = [json.loads(responses[x]["content"][0]["text"]) for x in (2, 3, 4)]
            external = {item["id"]: item["tool"] for item in data[0]["operations"]
                        if item["module"] in {"local-service", "webhook-out"}}
            self.assertEqual(external, {"local-service.status": "operation_query",
                                        "webhook-out.destinations": "operation_query",
                                        "webhook-out.send": "operation_execute"})
            self.assertEqual(data[1], {"status": 200, "data": {"ready": True}})
            self.assertEqual(data[2], {"destination": "test", "http_status": 202, "state": "delivered"})
            self.assertEqual(seen, [("GET", "/status?mode=read+only"), ("POST", "/event", {"type": "sample"})])

    def test_outgoing_post_is_received_and_visible_through_mcp(self):
        from homelab_commander.webhooks import Receiver, Route, Settings

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            inbox = folder / "inbox.sqlite"
            routes = {"roundtrip": Route(8000, None, None, "X-Signature", "X-Delivery")}
            with Receiver(("127.0.0.1", 0), Settings(inbox, routes)) as receiver:
                thread = threading.Thread(target=receiver.serve_forever, daemon=True)
                thread.start()
                incoming = folder / "incoming.json"
                outgoing = folder / "outgoing.json"
                incoming.write_text(json.dumps({"inbox": str(inbox), "routes": {"roundtrip": {}}}))
                outgoing.write_text(json.dumps({"destinations": {"loop": {
                    "url": f"http://127.0.0.1:{receiver.server_port}/webhooks/roundtrip"}}}))
                incoming.chmod(0o600)
                outgoing.chmod(0o600)
                def tool(i, mode, provider, resource, parameters):
                    route = {"write": "operation_execute", "read": "operation_query"}[mode]
                    return {"id": i, "method": "tools/call", "params": {"name": route, "arguments": {
                        "operation": f"{provider}.{resource}", "parameters": parameters}}}
                frames = [
                    {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                "clientInfo": {"name": "test", "version": "1"}}},
                    {"method": "notifications/initialized"},
                    tool(2, "write", "webhook-out", "send", {"destination": "loop", "payload": {"event": "sample"}}),
                    tool(3, "read", "webhook-in", "list_events", {"route": "roundtrip"}),
                ]
                try:
                    proc = subprocess.run(
                        [sys.executable, "-m", "homelab_commander.server"], check=True, timeout=15, text=True,
                        input="\n".join(json.dumps({"jsonrpc": "2.0", **frame}) for frame in frames) + "\n",
                        capture_output=True, env={**os.environ,
                            "HOMELAB_COMMANDER_WEBHOOKS_CONFIG": str(incoming),
                            "HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG": str(outgoing)},
                    )
                finally:
                    receiver.shutdown()
                    thread.join(timeout=3)
                found = {r["id"]: r["result"] for r in map(json.loads, proc.stdout.splitlines())}
                sent, read = [json.loads(found[x]["content"][0]["text"]) for x in (2, 3)]
                self.assertEqual(sent["http_status"], 202)
                receipt, = read["events"]
                self.assertEqual(receipt["route"], "roundtrip")
                self.assertEqual(receipt["seq"], 1)
                self.assertNotIn("body", receipt)
                self.assertNotIn("sample", proc.stdout)
