"""Route dependencies belong to each HTTP server, never process-global state."""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
import unittest

from homelab_commander.web_ui import OperatorAuth, make_server


class WebRouteIsolationTests(unittest.TestCase):
    def test_tune_and_operator_contexts_are_independent(self):
        checked = []
        with TemporaryDirectory() as tmp:
            def create_context(name):
                key = Path(tmp) / name
                key.write_text(name)
                auth = OperatorAuth(key)
                report = {"status": "checked_cached", "connection": "connected",
                          "evidence_state": "fresh", "report": {"manager": "apt", "packages": []}}
                actions = (lambda: [name], lambda target: report,
                           lambda target: checked.append((name, target)))
                server = make_server("127.0.0.1", 0, {"operations": []},
                                     operator=auth, tune_actions=actions)
                self.addCleanup(server.server_close)
                thread = Thread(target=server.serve_forever)
                thread.start()
                self.addCleanup(thread.join, 3)
                self.addCleanup(server.shutdown)
                return server, auth

            def call(server, token, method="GET", fields=None):
                headers = {"Authorization": "Bearer " + token}
                if fields:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    path = "/operator/tune" if method == "GET" else "/operator/tune/check"
                    conn.request(method, path, body=urlencode(fields) if fields else None, headers=headers)
                    response = conn.getresponse()
                    return response.status, response.read().decode()
                finally:
                    conn.close()

            a, auth_a = create_context("host-alpha")
            b, auth_b = create_context("host-bravo")
            status, html = call(a, "host-alpha")
            self.assertEqual(status, 200)
            self.assertIn("host-alpha", html)
            self.assertNotIn("host-bravo", html)
            self.assertEqual(call(b, "host-alpha")[0], 401)
            self.assertEqual(call(b, "host-bravo", "POST",
                                  {"csrf": auth_a.csrf, "target": "host-bravo"})[0], 403)
            self.assertEqual(call(a, "host-alpha", "POST",
                                  {"csrf": auth_a.csrf, "target": "host-alpha"})[0], 303)
            self.assertEqual(call(b, "host-bravo", "POST",
                                  {"csrf": auth_b.csrf, "target": "host-bravo"})[0], 303)
            self.assertEqual(checked, [("host-alpha", "host-alpha"), ("host-bravo", "host-bravo")])
