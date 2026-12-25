from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
import base64
import os
import unittest

from homelab_commander.approvals import ApprovalError
from homelab_commander.web_approval_issuer import IssuerServer
from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class WebApprovalTest(unittest.TestCase):
    def test_operator_only_browser_issue_does_not_run_an_action(self):
        calls = []
        def issue(args):
            calls.append(args)
            return {"grant": "fixture-grant", "expires": 123}

        def read(_):
            self.fail("Issuing must not run a Commander action")

        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            first = store.initialize()
            auth = BootstrapOperatorAuth(store)
            with make_server("127.0.0.1", 0, {"operations": []}, read=read,
                             operator=auth, bootstrap=store, issue_approval=issue) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()

                def request(path, fields=None, password=None):
                    headers = {}
                    if password:
                        headers["Authorization"] = "Basic " + base64.b64encode(("operator:" + password).encode()).decode()
                    if fields:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        conn.request("POST" if fields else "GET", path, urlencode(fields) if fields else None, headers)
                        response = conn.getresponse()
                        return response.status, response.read()

                path = "/operator/approvals/issue"
                args = {"csrf": auth.csrf, "principal": "fixture", "action": "example-op", "class": "write",
                        "parameters": '{"name":"example"}', "ttl": "300"}
                try:
                    self.assertEqual(request(path, args, first)[0], 401)
                    self.assertTrue(store.complete_setup(first, "local-operator-fixture"))
                    self.assertEqual(request(path)[0], 401)
                    self.assertEqual(request(path, dict(args, csrf=auth.setup_csrf), "local-operator-fixture")[0], 403)
                    self.assertEqual(request(path, dict(args, parameters="[]"), "local-operator-fixture")[0], 400)
                    self.assertEqual(calls, [])
                    self.assertIn(b"/operator/approvals/issue", request("/operator/approvals", password="local-operator-fixture")[1])
                    status, payload = request(path, args, "local-operator-fixture")
                    self.assertEqual(status, 200)
                    self.assertIn(b"fixture-grant", payload)
                    self.assertEqual(calls, [{"principal": "fixture", "action": "example-op", "class": "write",
                                              "parameters": {"name": "example"}, "ttl": 300}])
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_socket_requires_separate_web_mcp_and_issuer_identities(self):
        with self.assertRaises(ApprovalError):
            IssuerServer("/never-created", web_uid=os.geteuid(), mcp_uid=os.geteuid() + 1,
                         state_dir="unused", anchor="unused")
        with self.assertRaises(ApprovalError):
            IssuerServer("/never-created", web_uid=os.geteuid() + 1, mcp_uid=os.geteuid() + 1,
                         state_dir="unused", anchor="unused")
