"""Protocol targets through the production MCP stdio server and operator HTTP UI."""
import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from homelab_commander.web_target_headers import TargetHeaderEditor
from homelab_commander.web_ui import OperatorAuth, make_server


def _call(i, mode, operation, parameters=None):
    return {"id": i, "method": "tools/call", "params": {
        "name": "operation_query" if mode == "read" else "operation_execute",
        "arguments": {"operation": operation, "parameters": parameters or {}}}}


def _run(config, env, requests):
    frames = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
               "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
              {"method": "notifications/initialized"}, *requests]
    completed = subprocess.run([sys.executable, "-m", "homelab_commander.server"], check=False,
        text=True, timeout=30, input="\n".join(json.dumps({"jsonrpc": "2.0", **frame}) for frame in frames) + "\n",
        capture_output=True, env={**os.environ, "HOMELAB_COMMANDER_REST_CONFIG": str(config), **env})
    if completed.returncode:
        raise AssertionError(completed.stderr)
    return {r["id"]: r["result"] for r in map(json.loads, completed.stdout.splitlines())}


def _result(responses, i):
    return json.loads(responses[i]["content"][0]["text"])


class ProtocolTests(unittest.TestCase):
    def test_generic_soap_through_mcp(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                xml = ET.fromstring(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers["SOAPAction"], xml))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><ok>yes</ok></s:Body></s:Envelope>')

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            folder = Path(work)
            config = folder / "rest.json"
            config.write_text(json.dumps({"soap-example": {"protocol": "soap",
                "url": f"http://127.0.0.1:{server.server_port}/soap", "resources": {
                    "inspect": {"mode": "read", "namespace": "urn:fixture", "operation": "Inspect",
                                "action": "urn:fixture#Inspect", "parameters": ["name"]},
                    "change": {"namespace": "urn:fixture", "operation": "Change",
                               "action": "urn:fixture#Change", "parameters": ["name"]}}}}))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                responses = _run(config, {}, [
                    {"id": 2, "method": "tools/call", "params": {"name": "operation_discover", "arguments": {}}},
                    _call(3, "read", "soap-example.inspect", {"parameters": {"name": "<fixture&value>"}}),
                    _call(4, "write", "soap-example.change", {"parameters": {"name": "fixture"}})])
            finally:
                server.shutdown()
                thread.join(3)
            catalog = {item["id"]: item["tool"] for item in _result(responses, 2)["operations"]}
            self.assertEqual(catalog["soap-example.inspect"], "operation_query")
            self.assertEqual(catalog["soap-example.change"], "operation_execute")
            self.assertEqual(_result(responses, 3)["status"], 200)
            self.assertIn("yes", _result(responses, 4)["xml"])
            self.assertEqual(seen[0][:2], ("/soap", '"urn:fixture#Inspect"'))
            self.assertEqual(seen[0][2].find(".//{urn:fixture}Inspect/name").text, "<fixture&value>")
            self.assertEqual(seen[1][1], '"urn:fixture#Change"')

    @unittest.skipUnless(importlib.util.find_spec("websockets"), "WebSocket runtime dependency not installed")
    def test_home_assistant_websocket_through_mcp(self):
        from websockets.sync.server import serve
        seen = []
        secret = "synthetic-websocket-fixture-secret"

        def handler(socket):
            socket.send(json.dumps({"type": "auth_required"}))
            seen.append(json.loads(socket.recv(timeout=3)))
            socket.send(json.dumps({"type": "auth_ok"}))
            seen.append(json.loads(socket.recv(timeout=3)))
            socket.send(json.dumps({"id": 1, "type": "result", "success": True, "result": ["fixture"]}))

        with tempfile.TemporaryDirectory() as work, serve(handler, "127.0.0.1", 0) as server:
            folder = Path(work)
            config, token, mapping = [folder / p for p in ("rest.json", "token", "mapping.json")]
            token.write_text(secret)
            mapping.write_text(json.dumps({"credentials": {"ws-fixture": str(token)}}))
            token.chmod(0o600)
            mapping.chmod(0o600)
            config.write_text(json.dumps({"ws-example": {"protocol": "websocket",
                "url": f"ws://127.0.0.1:{server.socket.getsockname()[1]}/api/websocket",
                "auth": "home_assistant", "credential_ref": "ws-fixture",
                "resources": {"list": {"mode": "read", "message": {"type": "get_states", "id": 1}}}}}))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                responses = _run(config, {"HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(mapping)},
                                 [_call(2, "read", "ws-example.list")])
            finally:
                server.shutdown()
                thread.join(3)
            self.assertEqual(_result(responses, 2)["messages"][0]["result"], ["fixture"])
            self.assertEqual(seen, [{"type": "auth", "access_token": secret}, {"type": "get_states", "id": 1}])
            self.assertNotIn(secret, json.dumps(responses))

    @unittest.skipUnless(importlib.util.find_spec("websockets"), "WebSocket runtime dependency not installed")
    def test_generic_websocket_write_through_mcp(self):
        from websockets.sync.server import serve
        seen = []

        def handler(socket):
            seen.append(json.loads(socket.recv(timeout=3)))
            socket.send("accepted")
            socket.send(json.dumps({"state": "complete"}))

        with tempfile.TemporaryDirectory() as work, serve(handler, "127.0.0.1", 0) as server:
            config = Path(work) / "rest.json"
            config.write_text(json.dumps({"ws-generic": {"protocol": "websocket",
                "url": f"ws://127.0.0.1:{server.socket.getsockname()[1]}/ws",
                "resources": {"change": {"message": {"type": "change"}, "parameters": ["value"],
                                          "response_count": 2}}}}))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                responses = _run(config, {}, [
                    {"id": 2, "method": "tools/call", "params": {"name": "operation_discover", "arguments": {}}},
                    _call(3, "write", "ws-generic.change", {"parameters": {"value": 7}})])
            finally:
                server.shutdown()
                thread.join(3)
            catalog = {item["id"]: item["tool"] for item in _result(responses, 2)["operations"]}
            self.assertEqual(catalog["ws-generic.change"], "operation_execute")
            self.assertEqual(_result(responses, 3)["messages"], ["accepted", {"state": "complete"}])
            self.assertEqual(seen, [{"type": "change", "value": 7}])

    def test_operator_creates_both_protocols_and_rest_is_unchanged(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            rest, key = folder / "rest.json", folder / "operator.txt"
            original = {"rest-existing": {"url": "https://example.invalid", "resources": {
                "status": {"method": "GET", "path": "/status"}}}}
            rest.write_text(json.dumps(original))
            key.write_text("test-only-key")
            operator = OperatorAuth(key)
            editor = TargetHeaderEditor({"HOMELAB_COMMANDER_REST_CONFIG": str(rest)})
            with make_server("127.0.0.1", 0, {"operations": []}, editor=editor, operator=operator) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()

                def request(method="GET", fields=None, path="/operator/headers"):
                    client = HTTPConnection("127.0.0.1", server.server_port, timeout=4)
                    try:
                        headers = {"Authorization": "Basic " + base64.b64encode(b"operator:test-only-key").decode()}
                        if fields is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        client.request(method, path, urlencode(fields) if fields else None, headers)
                        response = client.getresponse()
                        return response.status, response.read()
                    finally:
                        client.close()

                try:
                    self.assertIn(b"?new=soap", request()[1])
                    self.assertNotIn(b'name="protocol"', request()[1])
                    self.assertIn(b'name="protocol"', request(path="/operator/headers?new=soap")[1])
                    common = {"intent": "create", "csrf": operator.csrf, "kind": "rest", "auth": "none",
                              "credential_ref": "", "api_key_header": ""}
                    soap = dict(common, protocol="soap", target="soap-fixture", url="https://example.invalid/soap",
                                resources=json.dumps({"status": {"namespace": "urn:fixture", "operation": "Status",
                                                                 "action": "urn:fixture#Status", "mode": "read"}}))
                    ws = dict(common, protocol="websocket", target="ws-fixture", url="wss://example.invalid/ws",
                              resources=json.dumps({"status": {"message": {"type": "status"}, "mode": "read"}}))
                    self.assertEqual(request("POST", soap)[0], 303)
                    self.assertEqual(request("POST", ws)[0], 303)
                    current = json.loads(rest.read_text())
                    self.assertEqual(current["soap-fixture"]["protocol"], "soap")
                    self.assertEqual(current["ws-fixture"]["protocol"], "websocket")
                    self.assertEqual(current["rest-existing"], original["rest-existing"])
                    page = request()[1]
                    self.assertIn("soap-fixture</strong> · SOAP".encode(), page)
                    self.assertIn("ws-fixture</strong> · WebSocket".encode(), page)
                finally:
                    server.shutdown()
                    thread.join(3)

