"""Exercise the API Targets operator entry point with real loopback adapters."""
import base64
from contextlib import closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import fritz_provider
from homelab_commander.web_target_headers import TargetHeaderEditor
from homelab_commander.web_ui import OperatorAuth, make_server


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, code, payload=b"", content_type="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        self.server.calls.append(("GET", self.path))
        if self.path == "/health":
            self.send_data(200, b'{"value":"private-response-123"}')
        else:
            self.send_data(404)

    def do_POST(self):
        self.server.calls.append(("POST", self.path))
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/mcp":
            request = json.loads(raw)
            method = request["method"]
            self.server.methods.append(method)
            if method == "notifications/initialized":
                self.send_data(202)
                return
            if method == "initialize":
                result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
            elif method == "tools/list":
                result = {"tools": [{"name": "private-response-123", "inputSchema": {"type": "object"}}]}
            else:
                self.send_data(400)
                return
            self.send_data(200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode())
        elif self.path == "/upnp/control/deviceinfo":
            if not self.headers.get("Authorization", "").startswith("Digest "):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Digest realm="fixture", nonce="fictional-nonce", qop="auth"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.server.fritz_authenticated = True
            soap = ('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                    '<u:GetDeviceLogResponse xmlns:u="urn:dslforum-org:service:DeviceInfo:1">'
                    '<NewDeviceLog>private-response-123</NewDeviceLog>'
                    '</u:GetDeviceLogResponse></s:Body></s:Envelope>')
            self.send_data(200, soap.encode(), "text/xml")
        else:
            self.send_data(404)


class ApiTargetWorkflowTest(unittest.TestCase):
    def test_operator_create_test_edit_delete_rest_mcp_fritz(self):
        with TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as peer:
            peer.calls, peer.methods, peer.fritz_authenticated = [], [], False
            serving_peer = threading.Thread(target=peer.serve_forever)
            serving_peer.start()
            try:
                self._exercise(Path(work), peer)
            finally:
                peer.shutdown()
                serving_peer.join(3)

    def _exercise(self, folder, peer):
        fritz = folder / "fritz.json"
        fritz.write_text("{}")
        fritz.chmod(0o600)
        env = {"HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR": str(folder / "state"),
               fritz_provider.ENV: str(fritz)}
        authfile = folder / "operator"
        authfile.write_text("test-only-key")
        operator = OperatorAuth(authfile)
        editor = TargetHeaderEditor(env)
        base = f"http://127.0.0.1:{peer.server_port}"
        paths = {"rest": Path(env["HOMELAB_COMMANDER_REST_CONFIG"]),
                 "mcp": Path(env["HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG"]), "fritz": fritz}
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, editor=editor) as web:
            serving = threading.Thread(target=web.serve_forever)
            serving.start()
            def request(method="GET", form=None, login=True, path=None):
                if path is None:
                    path = ("/operator/connections/external-mcp" if form.get("kind") == "mcp" else "/operator/connections/apis") if form is not None else "/operator/headers"
                headers = {}
                if login:
                    headers["Authorization"] = "Basic " + base64.b64encode(b"operator:test-only-key").decode()
                if form is not None:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                with closing(HTTPConnection("127.0.0.1", web.server_port, timeout=5)) as http:
                    http.request(method, path, urlencode(form) if form is not None else None, headers)
                    response = http.getresponse()
                    return response.status, response.read().decode(), response.getheader("Location")
            def fields(kind, target, intent, **extra):
                return {"kind": kind, "target": target, "intent": intent, "csrf": operator.csrf,
                        "revision": hashlib.sha256(paths[kind].read_bytes()).hexdigest(), **extra}
            def create(kind, target, **extra):
                return {"kind": kind, "target": target, "intent": "create", "csrf": operator.csrf, **extra}
            try:
                self.assertIn("No targets configured", request()[1])
                self.assertEqual(request(login=False)[0], 401)
                rest = create("rest", "service", url=base, auth="none", credential_ref="",
                              api_key_header="", resources=json.dumps({"health": {"method": "GET", "path": "/health"}}))
                self.assertEqual(request("POST", rest)[0], 303)
                write_only = create("rest", "write-only", url=base, auth="none", credential_ref="",
                                    api_key_header="", resources=json.dumps({"write": {"method": "POST", "path": "/change"}}))
                self.assertEqual(request("POST", write_only)[0], 303)
                mcp = create("mcp", "remote", url=base + "/mcp", auth="none", credential_ref="", api_key_header="")
                self.assertEqual(request("POST", mcp)[0], 303)
                router = create("fritz", "router", url=base, username="fixture-user", credential_ref="fixture-ref")
                self.assertEqual(request("POST", router)[0], 303)
                api_view = request(path="/operator/connections/apis")[1]
                mcp_view = request(path="/operator/connections/external-mcp")[1]
                self.assertIn('name="kind" value="rest"', api_view)
                self.assertIn('name="kind" value="fritz"', api_view)
                self.assertNotIn('name="kind" value="mcp"', api_view)
                self.assertNotIn('>remote</strong>', api_view)
                self.assertIn('name="kind" value="mcp"', mcp_view)
                self.assertNotIn('name="kind" value="rest"', mcp_view)
                self.assertNotIn('name="kind" value="fritz"', mcp_view)
                self.assertNotIn('>service</strong>', mcp_view)
                self.assertIn('>remote</strong>', mcp_view)
                self.assertEqual(request(path="/operator/connections/apis?kind=mcp&target=remote")[0], 400)
                self.assertEqual(request("POST", fields("mcp", "remote", "delete"), path="/operator/connections/apis")[0], 400)
                self.assertIn("remote", json.loads(paths["mcp"].read_text()))
                self.assertIn("Not tested", request()[1])
                form = fields("rest", "service", "test")
                self.assertEqual(request("POST", form, login=False)[0], 401)
                self.assertEqual(request("POST", dict(form, csrf="wrong"))[0], 403)
                self.assertEqual(request("POST", form)[0], 303)
                self.assertIn(("GET", "/health"), peer.calls)
                count = len(peer.calls)
                self.assertEqual(request("POST", fields("rest", "write-only", "test"))[0], 303)
                self.assertEqual(len(peer.calls), count)
                self.assertIn("No suitable read operation", request()[1])
                self.assertEqual(request("POST", fields("mcp", "remote", "test"))[0], 303)
                self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/list"])
                with patch.object(fritz_provider, "resolve_token", return_value="fixture-secret"):
                    self.assertEqual(request("POST", fields("fritz", "router", "test"))[0], 303)
                self.assertTrue(peer.fritz_authenticated)
                page = request()[1]
                self.assertEqual(page.count("Connection verified"), 3)
                self.assertIn("<time data-local-time datetime=", page)
                self.assertNotIn("private-response-123", page)
                self.assertNotIn("fixture-secret", page)
                self.assertNotIn("fixture-ref", page)
                self.assertIn('class="danger-button"', page)

                changed = fields("rest", "service", "edit", url=base + "/wrong", auth="none",
                                 credential_ref="", api_key_header="", resources="")
                self.assertEqual(request("POST", changed)[0], 303)
                self.assertEqual(request("POST", changed)[0], 409)
                self.assertIn("Not tested", request()[1])
                self.assertEqual(request("POST", fields("rest", "service", "test"))[0], 303)
                self.assertIn("Connection not confirmed", request()[1])
                self.assertEqual(json.loads(paths["rest"].read_text())["service"]["url"], base + "/wrong")
                for kind, target, details in (("mcp", "remote", {"url": base + "/mcp", "auth": "none", "credential_ref": "", "api_key_header": ""}),
                                              ("fritz", "router", {"url": base, "username": "updated-user", "credential_ref": ""})):
                    self.assertEqual(request("POST", fields(kind, target, "edit", **details))[0], 303)
                    self.assertEqual(request("POST", fields(kind, target, "delete"))[0], 303)
                    self.assertEqual(json.loads(paths[kind].read_text()), {})
                self.assertEqual(request("POST", fields("rest", "service", "delete"))[0], 303)
                self.assertEqual(set(json.loads(paths["rest"].read_text())), {"write-only"})
                self.assertEqual(request("POST", fields("rest", "write-only", "delete"))[0], 303)
                self.assertIn("No targets configured", request()[1])
            finally:
                web.shutdown()
                serving.join(3)
