"""Operator pages authorize requests without opening a separate password prompt."""
import base64
import http.client
import tempfile
import threading
import unittest

from homelab_commander.web_ui import BootstrapOperatorAuth, WebBootstrap, make_server


class SingleWebLoginTests(unittest.TestCase):
    def test_feature_routes_do_not_challenge_for_a_second_login(self):
        password = "operator-test-password"
        with tempfile.TemporaryDirectory() as work:
            database = WebBootstrap(work)
            self.assertTrue(database.complete_setup(database.initialize(), password))
            operator = BootstrapOperatorAuth(database)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, bootstrap=database,
                             issue_agent_install=lambda name: "test installer",
                             agent_updates=(lambda *_: {}, lambda *_: {})) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    def get(path, auth=None):
                        conn = http.client.HTTPConnection(*server.server_address, timeout=4)
                        try:
                            conn.request("GET", path, headers={"Authorization": auth} if auth else {})
                            response = conn.getresponse()
                            return response.status, response.getheader("WWW-Authenticate"), response.read()
                        finally:
                            conn.close()

                    code, challenge, _ = get("/")
                    self.assertEqual(code, 200)
                    self.assertIsNone(challenge)
                    auth = "Basic " + base64.b64encode(f"operator:{password}".encode()).decode()
                    self.assertEqual(get("/", auth)[:2], (200, None))
                    for route in ("/operator/host-agents/install", "/operator/host-agents/update",
                                  "/operator/audit", "/operator/approvals"):
                        with self.subTest(route=route):
                            self.assertEqual(get(route)[:2], (401, None))
                            self.assertEqual(get(route, auth)[:2], (200, None))
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
