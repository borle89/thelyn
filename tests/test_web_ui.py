from http.client import HTTPConnection
import json
import threading
import unittest
from urllib.parse import urlencode
from unittest.mock import patch
from io import StringIO

from homelab_commander.web_ui import make_server, mcp_read


class WebUITests(unittest.TestCase):
    def setUp(self):
        self.read_calls = []
        def read(args):
            self.read_calls.append(args)
            if args["operation"] == "infrascan.snapshot":
                return {"sources": [{"source":"docker", "target":"<vm>", "status":"partial",
                    "truncated":True, "items":[{"id":"docker/test", "name":"<unsafe>","state":"running"}]},
                    {"source":"proxmox.guests","status":"unavailable","items":[]},
                    {"source":"host-agent.profiles","target":"enrolled","status":"complete",
                     "refresh_supported":True,"items":[{"id":"host-agent/example/host","name":"example",
                    "state":"observed","scope":"enrolled-agent","observed_at":"2026-01-01T00:00:00Z",
                    "evidence":{"runtimes":["docker"],"operating_system":"<guest>"}}]}]}
            return {"ok": True}
        self.server = make_server("127.0.0.1", 0, {"operations": [
            {"id": "<img src=x>", "module": "<unsafe>", "tool": "operation_query", "read_only": True, "web_read": True,
             "description": "secret description", "parameters": {"credential": {"default": "secret default"}}},
            {"id": "second-provider.write", "module": "second-provider", "tool": "operation_execute", "read_only": False, "web_read": False},
            {"id": "mixed.status", "module": "mixed", "tool": "operation_job", "read_only": True, "web_read": True},
            {"id": "standalone.read", "module": "standalone", "tool": "operation_query", "read_only": True, "web_read": False},
            {"id": "infrascan.snapshot", "module": "infrascan", "tool": "operation_query", "read_only": True, "web_read": True},
        ]}, read=read)
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            conn.request(method, path)
            reply = conn.getresponse()
            return reply.status, dict(reply.getheaders()), reply.read()
        finally:
            conn.close()

    def test_get_overview_and_css(self):
        status, headers, body = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(b"<strong>thelyn</strong>", body)
        self.assertIn(b'href="/inventory"', body)
        self.assertNotIn(b"&lt;img src=x&gt;", body)
        status, _, body = self.call("GET", "/api/providers")
        self.assertEqual(status, 200)
        self.assertIn(b"Target editing is not configured", body)
        for hidden in (b"&lt;unsafe&gt;", b"second-provider", b"&lt;img src=x&gt;",
                       b"<img src=x>", b"secret description", b"secret default", b"credential"):
            self.assertNotIn(hidden, body)
        status, headers, css = self.call("GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b"@media", css)
        self.assertIn("text/css", headers["Content-Type"])

    def test_health_head_and_unavailable_routes(self):
        status, _, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["component"], "web-ui")
        status, _, body = self.call("HEAD", "/")
        self.assertEqual((status, body), (200, b""))
        status, headers, _ = self.call("POST", "/")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "GET, HEAD")
        self.assertEqual(self.call("GET", "/secrets")[0], 404)

    def test_registered_read_only(self):
        def url(operation, params="{}"):
            return "/api/read?" + urlencode(dict(operation=operation, parameters=params))
        self.assertEqual(self.call("GET", url("<img src=x>"))[0], 200)
        self.assertEqual(self.read_calls, [{"operation": "<img src=x>", "parameters": {}}])
        self.assertEqual(self.call("GET", url("second-provider.write"))[0], 400)
        self.assertEqual(self.call("GET", url("<img src=x>", "[]"))[0], 400)
        self.assertEqual(self.call("HEAD", url("<img src=x>"))[0], 400)
        self.assertEqual(self.call("GET", url("standalone.read"))[0], 400)
        self.assertEqual(self.call("GET", url("mixed.status"))[0], 200)
        self.assertEqual(len(self.read_calls), 2)

    def _mcp_case(self, *, read_only, web_read, tool):
        messages = [{"id": 1, "result": {}}, {"id": 2, "result": {"content": [{"text": json.dumps({"operations": [
            {"id": "gitea.file", "tool": tool, "read_only": read_only, "web_read": web_read}
        ]})}]}}, {"id": 3, "result": {"content": [{"text": "{}"}]}}]

        class Child:
            class SavedInput(StringIO):
                def close(self):
                    self.saved = self.getvalue()
                    super().close()

            def __init__(self):
                self.stdout = StringIO("".join(json.dumps(msg) + "\n" for msg in messages))
                self.stdin = self.SavedInput()

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.stdout.close()

            def wait(self, **_):
                return 0

        child = Child()
        args = {"operation": "gitea.file", "parameters": {}}
        with patch("homelab_commander.web_ui.subprocess.Popen", return_value=child) as process:
            if read_only and web_read:
                self.assertEqual(mcp_read(args), {})
            else:
                with self.assertRaises(ValueError):
                    mcp_read(args)
        process.assert_called_once()
        frames = [json.loads(line) for line in child.stdin.saved.splitlines()]
        self.assertEqual([frame["method"] for frame in frames[:3]],
                         ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(frames[2]["params"], {"name": "operation_discover", "arguments": {"operation": "gitea.file"}})
        if read_only and web_read:
            self.assertEqual(frames[3]["params"], {"name": tool, "arguments": args})
        else:
            self.assertEqual(len(frames), 3)

    def test_mcp_dispatcher_rechecks_read_metadata_on_same_process(self):
        for tool in ("operation_query", "operation_transfer", "operation_job", "operation_configure"):
            with self.subTest(tool=tool):
                self._mcp_case(read_only=True, web_read=True, tool=tool)
                self._mcp_case(read_only=False, web_read=True, tool=tool)
                self._mcp_case(read_only=True, web_read=False, tool=tool)

    def test_inventory_uses_only_registered_snapshot_and_escapes_results(self):
        self.assertIn(b'href="/inventory"', self.call("GET", "/")[2])
        self.assertEqual(self.read_calls, [])
        status, _, page = self.call("GET", "/inventory")
        self.assertEqual(status, 200)
        for word in ("Partial", "Unreachable", "Results truncated", "&lt;vm&gt;", "&lt;unsafe&gt;"):
            self.assertIn(word.encode(), page)
        self.assertNotIn(b"<unsafe>", page)
        self.assertEqual(self.call("GET", "/inventory?target=unconfigured")[0], 400)
        self.assertEqual(self.call("POST", "/inventory")[0], 405)
        self.assertEqual(self.read_calls, [{"operation": "infrascan.snapshot", "parameters": {}}])
        self.assertIn(b"Start scan", page)
        self.assertIn(b"Authenticated Agent profile", page)
        self.assertIn(b"&lt;guest&gt;", page)
        self.assertIn(b"data-local-time", page)
        self.assertEqual(self.call("GET", "/inventory?refresh=no")[0], 400)
        self.assertEqual(self.call("GET", "/inventory?refresh=1")[0], 200)
        self.assertEqual(self.read_calls[-1], {"operation": "infrascan.snapshot", "parameters": {"refresh_profiles": True}})
