"""Multipart file delivery through the public MCP entry point and real HTTP."""
import base64
import copy
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from homelab_commander.action_policy import classify
from homelab_commander.api_tools import bindings
from homelab_commander.rest_provider import RestError, configured_rest_providers
from homelab_commander.server import configured_registry


_SECRET = "synthetic-pdf-api-key"


def _file(data, filename="guide.pdf", media_type="application/pdf"):
    result = {"filename": filename, "content_base64": base64.b64encode(data).decode("ascii")}
    if media_type is not None:
        result["content_type"] = media_type
    return result


def _call(i, operation, parameters, tool="operation_execute"):
    return {"id": i, "method": "tools/call", "params": {"name": tool,
            "arguments": {"operation": operation, "parameters": parameters}}}


def _request(i, name, arguments):
    return {"id": i, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def _response(responses, i):
    return json.loads(responses[i]["content"][0]["text"])


class MultipartTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        folder = Path(work.name)
        self.config = folder / "rest.json"
        token, mapping = folder / "token", folder / "mapping.json"
        token.write_text(_SECRET)
        mapping.write_text(json.dumps({"credentials": {"fixture": str(token)}}))
        token.chmod(0o600)
        mapping.chmod(0o600)
        self.env = {"HOMELAB_COMMANDER_REST_CONFIG": str(self.config),
                    "HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(mapping)}
        self.spec = {
            "url": "http://127.0.0.1:1",
            "auth": "api_key",
            "credential_ref": "fixture",
            "resources": {
                "upload": {"method": "POST", "path": "/api/v1/storage/{folder}", "query": ["mode"],
                           "multipart": {"files": ["file"], "optional_files": ["historyBundle"],
                                         "fields": ["title"]}},
                "create": {"method": "POST", "path": "/json", "body": True},
                "status": {"method": "GET", "path": "/status"},
            },
        }

    def _write_config(self):
        self.config.write_text(json.dumps({"pdf-fixture": self.spec}))
        self.config.chmod(0o600)

    def _run(self, requests):
        self._write_config()
        frames = [
            {"id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "multipart-test", "version": "1"}}},
            {"method": "notifications/initialized"}, *requests,
        ]
        run = subprocess.run([sys.executable, "-m", "homelab_commander.server"], check=False,
            text=True, timeout=30, input="\n".join(json.dumps({"jsonrpc": "2.0", **f}) for f in frames) + "\n",
            capture_output=True, env={**os.environ, **self.env})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(_SECRET, run.stdout + run.stderr)
        return {r["id"]: r["result"] for r in map(json.loads, run.stdout.splitlines())}, run.stderr

    def _serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.spec["url"] = f"http://127.0.0.1:{server.server_port}"

    def test_real_mcp_to_http_multipart_and_existing_json(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                content = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, dict(self.headers.items()), content))
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id":"fixture-document"}')

        self._serve(Handler)
        content = b"%PDF-1.7\n" + bytes(range(256)) * 1008 + b"\n%%EOF\n"
        parameters = {"path": {"folder": "my files"}, "query": {"mode": "create"},
                      "multipart": {"files": {"file": _file(content, "Anleitung.pdf"),
                                              "historyBundle": _file(b"", "history.json", None)},
                                    "fields": {"title": "Grüße aus dem Kinderzimmer"}}}
        responses, audit = self._run([
            _request(2, "operation_discover", {"module": "pdf-fixture"}),
            _call(3, "pdf-fixture.upload", parameters),
            _call(4, "pdf-fixture.create", {"body": {"fixture": 42}}),
        ])
        operations = {o["id"]: o for o in _response(responses, 2)["operations"]}
        upload = operations["pdf-fixture.upload"]
        self.assertEqual(upload["tool"], "operation_execute")
        self.assertFalse(upload["read_only"])
        schema = upload["parameters"]["properties"]["multipart"]
        files = schema["properties"]["files"]
        self.assertEqual(files["required"], ["file"])
        self.assertEqual(set(files["properties"]), {"file", "historyBundle"})
        self.assertEqual(_response(responses, 3), {"status": 201, "data": {"id": "fixture-document"}})
        self.assertEqual(_response(responses, 4)["status"], 201)
        self.assertEqual(len(received), 2)
        route, headers, body = received[0]
        self.assertEqual(route, "/api/v1/storage/my%20files?mode=create")
        headers = {key.lower(): val for key, val in headers.items()}
        self.assertEqual(headers["x-api-key"], _SECRET)
        self.assertTrue(headers["content-type"].startswith("multipart/form-data; boundary="))
        message = BytesParser(policy=policy.default).parsebytes(
            b"MIME-Version: 1.0\r\nContent-Type: " + headers["content-type"].encode() + b"\r\n\r\n" + body)
        parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
        self.assertEqual(set(parts), {"file", "historyBundle", "title"})
        self.assertEqual(parts["file"].get_filename(), "Anleitung.pdf")
        self.assertEqual(parts["file"].get_content_type(), "application/pdf")
        self.assertEqual(parts["file"].get_payload(decode=True), content)
        self.assertEqual(parts["historyBundle"].get_content_type(), "application/octet-stream")
        self.assertEqual(parts["historyBundle"].get_payload(decode=True), b"")
        self.assertEqual(parts["title"].get_payload(decode=True).decode(), "Grüße aus dem Kinderzimmer")
        self.assertEqual(json.loads(received[1][2]), {"fixture": 42})
        self.assertNotIn(base64.b64encode(content).decode(), audit)
        self.assertNotIn("Grüße aus dem Kinderzimmer", audit)
        self.assertNotIn("Anleitung.pdf", audit)

    def test_reject_invalid_configuration_and_operation_is_existing_api_action(self):
        self._write_config()
        registry = configured_registry(self.env)
        binding = bindings(registry)[("operation_execute", "pdf-fixture.upload")]
        self.assertEqual(classify(binding), ("external.api",))
        self.assertFalse(binding.read_only)
        entry = self.spec["resources"]["upload"]
        original = copy.deepcopy(entry)
        malformed = [
            {**original, "body": True},
            {**original, "method": "GET"},
            {**original, "method": "HEAD"},
            {**original, "multipart": True},
            {**original, "multipart": {"files": []}},
            {**original, "multipart": {"files": ["file", "file"]}},
            {**original, "multipart": {"files": ["file"], "fields": ["file"]}},
            {**original, "multipart": {"files": ["file"], "optional_files": ["bad\r\nname"]}},
            {**original, "multipart": {"files": ["file"], "url": "https://other.invalid"}},
        ]
        for value in malformed:
            self.spec["resources"]["upload"] = value
            self._write_config()
            with self.subTest(value=value), self.assertRaisesRegex(RestError, "^REST provider configuration invalid$"):
                configured_rest_providers(self.env)

    def test_invalid_upload_never_reaches_receiver(self):
        self._write_config()
        provider = configured_rest_providers(self.env)["pdf-fixture"]["write"]
        validate = next(op[-1] for op in provider if op[0] == "upload")
        payload = {"path": {"folder": "personal"}, "multipart": {"files": {"file": _file(b"pdf")}}}
        self.assertTrue(validate(payload))
        variations = [
            {"files": {}},
            {"files": {"unexpected": _file(b"pdf")}},
            {"files": {"file": _file(b"pdf", "/tmp/file.pdf")}},
            {"files": {"file": _file(b"pdf", "x\r\nX-Injected: yes")}},
            {"files": {"file": _file(b"pdf", media_type="text/plain\r\nX-Injected: yes")}},
            {"files": {"file": {"filename": "guide.pdf", "content_base64": "un!valid"}}},
            {"files": {"file": {"filename": "guide.pdf", "content_base64": "Zh=="}}},
            {"files": {"file": {**_file(b"pdf"), "path": "/tmp/file.pdf"}}},
            {"files": {"file": _file(b"pdf")}, "fields": {"unexpected": "value"}},
            {"files": {"file": _file(b"pdf")}, "fields": {"title": 123}},
            {"files": {"file": _file(b"X" * (800 * 1024))}},
        ]
        for bad in variations:
            with self.subTest(kind=str(type(bad)), keys=list(bad)):
                self.assertFalse(validate({**payload, "multipart": bad}))
        self.assertFalse(validate({**payload, "body": {}}))
        self.assertFalse(validate({**payload, "url": "https://other.invalid"}))
        self.assertFalse(validate({"path": {"folder": "personal"}}))

        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(self.path)
                self.send_response(200)
                self.end_headers()

        self._serve(Handler)
        bad = {**payload, "multipart": {"files": {"file": {"filename": "x", "content_base64": "bad!"}}}}
        responses, _ = self._run([_call(2, "pdf-fixture.upload", bad),
                                  _call(3, "pdf-fixture.upload", payload, "operation_query")])
        self.assertTrue(responses[2]["isError"])
        self.assertTrue(responses[3]["isError"])
        self.assertEqual(seen, [])

    def test_auth_failure_and_redirect_are_not_retried_or_reflected(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                seen.append(self.path)
                case = self.path.rsplit("/", 1)[-1]
                if case == "reflected":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"echoed": _SECRET}).encode())
                elif case == "redirect":
                    self.send_response(307)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                else:
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(_SECRET.encode())

        self._serve(Handler)
        params = lambda case: {"path": {"folder": case}, "multipart": {"files": {"file": _file(b"test")}}}
        cases = ["forbidden", "redirect", "reflected"]
        responses, _ = self._run([_call(i, "pdf-fixture.upload", params(case)) for i, case in enumerate(cases, 2)])
        for i in range(2, 5):
            self.assertTrue(responses[i]["isError"])
        self.assertEqual(seen, ["/api/v1/storage/" + case for case in cases])
