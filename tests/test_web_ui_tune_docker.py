from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_ui import OperatorAuth, make_server
from homelab_commander.web_tune_docker import OPERATIONS


class DockerTuneWebTests(unittest.TestCase):
    def test_real_http_manual_exact_check_and_unavailable_apply(self):
        with TemporaryDirectory() as work:
            token = Path(work) / "credential"
            token.write_text("test-operator-key")
            operator = OperatorAuth(token)
            container_id = "a" * 64
            calls = []
            catalog = {"operations": [{"id": op, "module": "docker", "tool": "operation_query",
                                       "web_read": True, "read_only": True} for op in OPERATIONS]}

            def read(request):
                calls.append(request)
                if request["operation"] == "docker.hosts":
                    return {"hosts": [{"target": "engine"}]}
                if request["operation"] == "docker.update_inventory":
                    return {"items": [{"id": container_id, "names": ["web"], "state": "running",
                                       "project": "test", "service": "web", "kind": "compose_service"}]}
                if request["operation"] == "docker.check_container_update":
                    self.assertEqual(request["parameters"], {"target": "engine", "container_id": container_id})
                    return {"status": "digest_differs", "reference": "docker.io/library/nginx:stable",
                            "installed_image_id": "sha256:old", "installed_digests": ["sha256:before"],
                            "registry_digest": "sha256:after", "apply_supported": False}
                self.fail(request)

            with make_server("127.0.0.1", 0, catalog, read=read, operator=operator) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def call(method, path, authorized=False, fields=None):
                        headers = {"Authorization": "Bearer test-operator-key"} if authorized else {}
                        if fields:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        try:
                            conn.request(method, path, body=urlencode(fields) if fields else None, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read().decode()
                        finally:
                            conn.close()

                    page = "/operator/tune/docker"
                    trigger = page + "/check"
                    fields = {"csrf": operator.csrf, "target": "engine", "container_id": container_id}
                    self.assertEqual(call("GET", page)[0], 401)
                    self.assertEqual(call("POST", trigger, fields=fields)[0], 401)
                    status, html = call("GET", page, authorized=True)
                    self.assertEqual(status, 200)
                    self.assertIn("test / web", html)
                    self.assertIn("Check image", html)
                    self.assertFalse(any(c["operation"] == "docker.check_container_update" for c in calls))
                    self.assertEqual(call("POST", trigger, True, dict(fields, csrf="bad"))[0], 403)
                    self.assertEqual(call("POST", trigger, True, dict(fields, container_id="b" * 64))[0], 400)
                    status, html = call("POST", trigger, True, fields)
                    self.assertEqual(status, 200)
                    self.assertIn("Registry digest differs", html)
                    self.assertIn("sha256:before", html)
                    self.assertIn("sha256:after", html)
                    self.assertIn("application is not available", html)
                    self.assertEqual(len([c for c in calls if c["operation"] == "docker.check_container_update"]), 1)
                finally:
                    server.shutdown()
                    thread.join(3)
