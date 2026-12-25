"""Exercise the native operator forms through HTTP and into actual request builders."""
import base64
from email.message import Message
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import external_mcp, rest_provider
from homelab_commander.web_target_headers import TargetHeaderEditor
from homelab_commander.web_ui import OperatorAuth, make_server


def _send(server, method, uri, auth=None, form=None):
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    headers = {"Authorization": auth} if auth else {}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        conn.request(method, uri, body=urlencode(form, doseq=True) if form is not None else None, headers=headers)
        with conn.getresponse() as response:
            return response.status, response.read().decode(), dict(response.headers)
    finally:
        conn.close()


class _Capture:
    def __init__(self):
        self.headers = []

    def open(self, request, timeout):
        self.headers.append({k.lower(): v for k, v in request.header_items()})
        status, content = 200, {"up": True}
        if request.method == "POST":
            event = json.loads(request.data)
            if event["method"] == "notifications/initialized":
                status, content = 202, None
            else:
                result = ({"protocolVersion": "2025-11-25", "capabilities": {}}
                          if event["method"] == "initialize" else {"tools": []})
                content = {"jsonrpc": "2.0", "id": event["id"], "result": result}
        reply = BytesIO(json.dumps(content).encode() if content is not None else b"")
        reply.status = status
        reply.headers = Message()
        reply.headers["Content-Type"] = "application/json"
        return reply


class OperatorHeaderWebTests(TestCase):
    def test_operator_only_cross_origin_protection_and_both_outbound_adapters(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            auth = folder / "operator.token"
            auth.write_text("test-operator-key\n")
            operator = OperatorAuth(auth)
            basic = "Basic " + base64.b64encode(b"operator:test-operator-key").decode()
            rest_path, mcp_path = folder / "rest.json", folder / "mcp.json"
            initial = {"url": "https://pdf.example.invalid/mcp", "credential_ref": "primary",
                       "auth": "api_key", "headers": {"X-Workspace": "before", "Authorization": "retained-secret"}}
            rest_path.write_text(json.dumps({"pdf": {**initial, "resources": {
                "status": {"method": "GET", "path": "/status"},
            }}}))
            mcp_path.write_text(json.dumps({"pdf": initial}))
            env = {"HOMELAB_COMMANDER_REST_CONFIG": str(rest_path), external_mcp.CONFIG: str(mcp_path)}
            read = lambda _: self.fail("editor should not issue a generic MCP request")
            with make_server("127.0.0.1", 0, {"operations": []}, read=read,
                             operator=operator, editor=TargetHeaderEditor(env)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    self.assertEqual(_send(server, "GET", "/")[0], 200)
                    self.assertEqual(_send(server, "GET", "/operator/headers?kind=rest&target=pdf")[0], 401)
                    self.assertEqual(_send(server, "POST", "/operator/headers", "Bearer oauth-read",
                                           {"kind": "rest"})[0], 401)
                    for kind in ("rest", "mcp"):
                        uri = "/operator/headers?" + urlencode({"kind": kind, "target": "pdf"})
                        code, html, _ = _send(server, "GET", uri, basic)
                        self.assertEqual(code, 200)
                        self.assertIn('placeholder="X-API-KEY" value=""', html)
                        self.assertNotIn('value="before"', html)
                        self.assertNotIn("retained-secret", html)
                        self.assertNotIn("test-operator-key", html)
                        headers_form = html.rsplit('<form method="post" action="/operator/headers">', 1)[-1].split("</form>", 1)[0]
                        fields = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]+)"', headers_form))
                        form = {**fields, "api_key_header": "X-Changed-Key",
                                "name": ["X-Workspace", "X-Other", "Authorization"],
                                "type": ["value", "credential_ref", "preserve"],
                                "entry": ["after", "secondary", ""],
                                "prefix": ["", "Key ", ""]}
                        self.assertEqual(_send(server, "POST", "/operator/headers", basic,
                                               {**form, "csrf": "wrong"})[0], 403)
                        code, _, headers = _send(server, "POST", "/operator/headers", basic, form)
                        self.assertEqual(code, 303)
                        code, html, _ = _send(server, "GET", headers["Location"], basic)
                        self.assertEqual(code, 200)
                        self.assertIn('value="X-Changed-Key"', html)
                        self.assertNotIn('value="after"', html)
                        self.assertIn('value="secondary"', html)
                        self.assertNotIn("retained-secret", html)
                        self.assertEqual(_send(server, "POST", "/operator/headers", basic, form)[0], 409)
                    self.assertEqual(_send(server, "POST", "/api/read", basic, {"operation": "other"})[0], 405)
                finally:
                    server.shutdown()
                    thread.join()

            self.assertIn("retained-secret", rest_path.read_text())  # not leaked or unintentionally cleared
            for provider in (rest_provider, external_mcp):
                peer = _Capture()
                with (patch.object(provider, "build_opener", return_value=peer),
                      patch.object(provider, "resolve_token", side_effect={
                          "primary": "known-fake-primary", "secondary": "known-fake-secondary",
                      }.__getitem__)):
                    if provider is rest_provider:
                        rest_provider.configured_rest_providers(env)["pdf"]["read"][0][2]()
                    else:
                        external_mcp.configured_external_mcp(env)["read"][0][2]("pdf")
                self.assertTrue(peer.headers)
                for header in peer.headers:
                    self.assertEqual(header["x-workspace"], "after")
                    self.assertEqual(header["x-changed-key"], "known-fake-primary")
                    self.assertEqual(header["x-other"], "Key known-fake-secondary")
                    self.assertNotIn("x-api-key", header)
