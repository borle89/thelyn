"""Operator-only creation of an API target through the real HTTP entry point."""
import base64
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.fritz_provider import ENV as FRITZ_CONFIG, fritz_operations
from homelab_commander.web_target_headers import TargetHeaderEditor
from homelab_commander.web_ui import OperatorAuth, make_server
if __package__:
    from .test_web_ui_api_samples_browser import Examples
else:
    from test_web_ui_api_samples_browser import Examples


class WebTargetCreationTest(unittest.TestCase):
    def test_create_rest_and_mcp_targets_preserves_existing_entries(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            rest, mcp, key = [folder / p for p in ("rest.json", "mcp.json", "operator.txt")]
            existing = {"existing": {"url": "https://existing.invalid",
                        "resources": {"status": {"method": "GET", "path": "/status"}}}}
            rest.write_text(json.dumps(existing), encoding="utf-8")
            mcp.write_text("{}", encoding="utf-8")
            key.write_text("test-only-key", encoding="utf-8")
            operator = OperatorAuth(key)
            editor = TargetHeaderEditor({"HOMELAB_COMMANDER_REST_CONFIG": str(rest),
                                         "HOMELAB_COMMANDER_EXTERNAL_MCP_CONFIG": str(mcp)})
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, editor=editor) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                def request(method, fields=None, login=True, path="/operator/headers"):
                    from contextlib import closing
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                        headers = {}
                        if login:
                            headers["Authorization"] = "Basic " + base64.b64encode(b"operator:test-only-key").decode()
                        if fields is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        client.request(method, path,
                                       urlencode(fields) if fields is not None else None, headers)
                        response = client.getresponse()
                        return response.status, response.read()
                try:
                    choices = request("GET")[1]
                    self.assertIn(b"Choose connection type", choices)
                    for name in (b"rest", b"soap", b"websocket", b"mcp"):
                        self.assertIn(b"?new="+name, choices)
                    self.assertNotIn(b'name="resources"', choices)
                    self.assertNotIn(b'name="credential_ref"', choices)
                    self.assertEqual(request("GET", path="/operator/headers?new=unknown")[0], 400)
                    soap = request("GET", path="/operator/headers?new=soap")[1]
                    self.assertIn(b"SOAP setup", soap)
                    self.assertIn(b'value="soap" selected', soap)
                    self.assertIn(b'"operation":"GetStatus"', soap)
                    self.assertNotIn(b'External MCP servers setup', soap)
                    socket = request("GET", path="/operator/headers?new=websocket")[1]
                    self.assertIn(b'WebSocket setup', socket)
                    self.assertIn(b'value="websocket" selected', socket)
                    mcp_page = request("GET", path="/operator/headers?new=mcp")[1]
                    self.assertIn(b'External MCP servers setup', mcp_page)
                    self.assertNotIn(b'name="resources"', mcp_page)
                    landing = request("GET", path="/operator/headers?new=rest")[1]
                    self.assertIn(b"REST setup", landing)
                    self.assertNotIn(b'External MCP servers setup', landing)
                    self.assertIn(b'name="viewport"', landing)
                    self.assertIn(b'placeholder="X-API-KEY"', landing)
                    self.assertIn(b'Replace operations with selected sample', landing)
                    self.assertIn(b'data-use-operation-example', landing)
                    self.assertIn(b'src="/navigation.js"', landing)
                    self.assertIn(b'<details open><summary>Operation examples', landing)
                    self.assertIn(b'"multipart":{"files":["file"]}', landing)
                    form = {"intent":"create", "kind":"rest", "target":"stirling-rest",
                            "url":"https://pdf.invalid", "auth":"api_key", "credential_ref":"stirling",
                            "resources":json.dumps({"health":{"method":"GET","path":"/api/v1/info/health"},
                                                    "upload":{"method":"POST","path":"/api/v1/storage/files",
                                                              "multipart":{"files":["file"]}}}),
                            "csrf":operator.csrf, "api_key_header":"X-Tenant-Key"}
                    self.assertEqual(request("POST", form, login=False)[0], 401)
                    self.assertEqual(request("POST", dict(form, csrf="wrong"))[0], 403)
                    self.assertEqual(request("POST", dict(form, url="file:///tmp/evil"))[0], 400)
                    self.assertEqual(json.loads(rest.read_text()), existing)
                    self.assertEqual(request("POST", dict(form, auth="Bearer"))[0], 400)
                    self.assertEqual(request("POST", form)[0], 303)
                    self.assertEqual(json.loads(rest.read_text())["existing"], existing["existing"])
                    self.assertEqual(json.loads(rest.read_text())["stirling-rest"]["credential_ref"], "stirling")
                    self.assertEqual(json.loads(rest.read_text())["stirling-rest"]["api_key_header"], "X-Tenant-Key")
                    self.assertEqual(json.loads(rest.read_text())["stirling-rest"]["resources"]["upload"]["multipart"], {"files": ["file"]})
                    self.assertEqual(request("POST", form)[0], 409)
                    parser = Examples()
                    parser.feed(landing.decode())
                    examples = {"rest": "https://rest.invalid", "soap": "https://soap.invalid",
                                "websocket": "ws://socket.invalid"}
                    for protocol, url in examples.items():
                        operations = json.loads(parser.examples[protocol])
                        candidate = dict(form, target=protocol, url=url, protocol=protocol,
                                         auth="none", credential_ref="", api_key_header="")
                        if protocol != "rest":
                            # The prefilled REST operation does not match these protocols.
                            self.assertEqual(request("POST", candidate)[0], 400)
                            self.assertNotIn(protocol, json.loads(rest.read_text()))
                        candidate["resources"] = json.dumps(operations)
                        self.assertEqual(request("POST", candidate)[0], 303)
                        self.assertEqual(json.loads(rest.read_text())[protocol]["resources"], operations)
                    mcp_form = {k:v for k,v in form.items() if k != "resources"}
                    self.assertEqual(request("POST", dict(mcp_form, kind="mcp", target="pdf",
                                                        url="https://pdf.invalid/mcp", api_key_header=""))[0], 303)
                    self.assertEqual(json.loads(mcp.read_text())["pdf"]["auth"], "api_key")
                    self.assertNotIn("api_key_header", json.loads(mcp.read_text())["pdf"])
                    page = request("GET")[1]
                    self.assertIn(b"stirling-rest", page)
                    self.assertNotIn(b"test-only-key", page)
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_create_fritz_targets_through_the_existing_operator_session(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            target_map, key = folder / "fritz.json", folder / "operator.txt"
            target_map.write_text("{}", encoding="utf-8")
            target_map.chmod(0o600)
            key.write_text("test-only-key", encoding="utf-8")
            env = {FRITZ_CONFIG: str(target_map)}
            operator = OperatorAuth(key)
            editor = TargetHeaderEditor(env)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, editor=editor) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()

                def request(method="GET", path="/operator/headers", form=None, login=True):
                    from contextlib import closing
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                        headers = {}
                        if login:
                            headers["Authorization"] = "Basic " + base64.b64encode(b"operator:test-only-key").decode()
                        if form is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        client.request(method, path, urlencode(form) if form is not None else None, headers)
                        resp = client.getresponse()
                        return resp.status, resp.getheader("Location"), resp.read()

                try:
                    code, _, choices = request()
                    self.assertEqual(code, 200)
                    self.assertIn(b"?new=fritz", choices)
                    self.assertNotIn(b'name="username"', choices)
                    self.assertNotIn(b'name="credential_ref"', choices)
                    self.assertEqual(request(path="/operator/headers?new=rest")[0], 400)
                    code, _, landing = request(path="/operator/headers?new=fritz")
                    self.assertEqual(code, 200)
                    self.assertIn(b"Add FRITZ!Box (TR-064)", landing)
                    self.assertNotIn(b'type="password"', landing)
                    fields = {"intent": "create", "kind": "fritz", "target": "mesh-master",
                              "url": "http://192.0.2.1:49000", "username": "commander",
                              "credential_ref": "stored-fritz-access", "csrf": operator.csrf}
                    self.assertEqual(request("POST", form=fields, login=False)[0], 401)
                    self.assertEqual(request("POST", form=dict(fields, csrf="wrong"))[0], 403)
                    self.assertEqual(request("POST", form=dict(fields, url="http://user:secret@192.0.2.1:49000"))[0], 400)
                    self.assertEqual(request("POST", form=dict(fields, password="must-not-save"))[0], 400)
                    self.assertEqual(target_map.read_text(), "{}")
                    code, location, _ = request("POST", form=fields)
                    self.assertEqual(code, 303)
                    code, _, saved = request(path=location)
                    self.assertEqual(code, 200)
                    self.assertIn(b"Restart the Thelyn Core", saved)
                    self.assertNotIn(b"stored-fritz-access", saved)
                    self.assertEqual(request("POST", form=fields)[0], 409)
                    self.assertEqual(request("POST", form=dict(fields, target="mesh-client",
                                                               url="http://192.0.2.2:49000"))[0], 303)
                    self.assertEqual(target_map.stat().st_mode & 0o777, 0o600)
                    config = json.loads(target_map.read_text())
                    self.assertEqual(config["mesh-client"]["credential_ref"], config["mesh-master"]["credential_ref"])
                    operations = fritz_operations(env)  # This is the Core's real config loader.
                    mesh = next(op for op in operations["read"] if op[0] == "mesh")
                    self.assertEqual(mesh[3]["target"]["enum"], ["mesh-client", "mesh-master"])
                finally:
                    server.shutdown()
                    thread.join(3)
