from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from homelab_commander import installation_inventory
from homelab_commander.policy_runtime import Actor, Role
from homelab_commander.policy_startup import PolicyRuntime
from homelab_commander.web_ai_clients import AiClientPages
from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class SetupMcpAddressTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bootstrap = WebBootstrap(root / "bootstrap")
        self.start = self.bootstrap.initialize()
        self.operator = BootstrapOperatorAuth(self.bootstrap)
        self.actor = Actor("operator:fixture", Role.OPERATOR)
        self.registry = PolicyRuntime(root / "policy").clients
        self.defaults = ("https://192.168.10.2:18449/mcp", "")
        pages = AiClientPages(self.registry, self.actor, defaults=self.defaults)
        self.addresses = patch.object(installation_inventory, "local_host_addresses", create=True)
        self.addresses = self.addresses.start()
        self.addCleanup(patch.stopall)
        self.addresses.return_value = ["192.168.10.9"]
        self.server = make_server("127.0.0.1", 0, {"operations": []},
                                  operator=self.operator, bootstrap=self.bootstrap, ai_client_pages=pages)
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def call(self, path, *, form=None, cookie=None):
        headers = {}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if cookie:
            headers["Cookie"] = cookie
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)) as conn:
            conn.request("GET" if form is None else "POST", path,
                         urlencode(form) if form is not None else None, headers)
            reply = conn.getresponse()
            return reply.status, reply.read().decode(), dict(reply.getheaders())

    def setup(self, **fields):
        form = {"csrf": self.operator.setup_csrf, "username": "Admin", "start": self.start,
                "new": "fixture-long-password", "repeat": "fixture-long-password"}
        form.update(fields)
        return self.call("/setup", form=form)

    def test_one_host_address_is_selected_and_persisted(self):
        status, page, _ = self.call("/setup")
        url = "https://192.168.10.9:18449/mcp"
        self.assertEqual(status, 200)
        self.assertIn(f'<option value="{url}" selected>', page)
        self.assertNotIn('name="public"', page)
        status, _, headers = self.setup(setup_local=url, setup_local_manual="")
        self.assertEqual(status, 303)
        self.assertEqual(self.registry.endpoints(self.actor), (url, ""))
        self.assertEqual(self.call("/setup")[0], 404)
        self.assertEqual(self.setup(setup_local_manual="https://192.168.10.12:18449/mcp")[0], 403)
        self.assertEqual(self.registry.endpoints(self.actor), (url, ""))
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn(url, self.call("/operator/mcp-settings", cookie=cookie)[1])

    def test_multiple_candidates_include_bracketed_ipv6_and_manual_overrides(self):
        self.addresses.return_value = ["192.168.10.9", "fd00::7"]
        status, page, _ = self.call("/setup")
        self.assertEqual(status, 200)
        self.assertIn('<option value="" selected>', page)
        self.assertIn('<option value="https://[fd00::7]:18449/mcp">', page)
        status, _, _ = self.setup(setup_local="https://[fd00::7]:18449/mcp",
                                  setup_local_manual="http://192.168.10.30:8080")
        self.assertEqual(status, 303)
        self.assertEqual(self.registry.endpoints(self.actor), ("http://192.168.10.30:8080/mcp", ""))

    def test_no_evidence_manual_optional_and_existing_data_preserved(self):
        self.addresses.return_value = []
        status, page, _ = self.call("/setup")
        self.assertEqual(status, 200)
        self.assertNotIn('<select name="setup_local">', page)
        self.assertIn('name="setup_local_manual"', page)
        self.assertEqual(self.setup(setup_local_manual="invalid")[0], 400)
        self.assertEqual(self.bootstrap.state(), "setup")
        self.registry.save_endpoints(self.actor, "https://192.168.10.10/mcp", "https://public.example.invalid/mcp")
        status, _, headers = self.setup(setup_local_manual="https://192.168.10.11/mcp")
        self.assertEqual((status, headers["Location"]), (303, "/operator/mcp-settings#endpoint-settings"))
        self.assertEqual(self.registry.endpoints(self.actor), ("https://192.168.10.10/mcp", "https://public.example.invalid/mcp"))

    def test_legacy_setup_without_address_and_invalid_selection(self):
        self.assertEqual(self.setup(setup_local="https://192.168.10.99:18449/mcp")[0], 400)
        self.assertEqual(self.bootstrap.state(), "setup")
        self.assertEqual(self.setup()[0], 303)
        self.assertEqual(self.registry.endpoints(self.actor, default=self.defaults), self.defaults)


if __name__ == "__main__":
    unittest.main()
