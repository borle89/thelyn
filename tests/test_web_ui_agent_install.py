"""Authenticated browser onboarding exercises the real shared issuer."""
from http.client import HTTPConnection
from html import unescape
import re
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.agent_enrollment import issuer_from_env
from homelab_commander.host_client import AgentRegistry
from homelab_commander.web_ui import OperatorAuth, make_server


class AgentInstallWebTests(unittest.TestCase):
    def test_operator_and_csrf_gate_real_issuer(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            token = folder / "credential"
            token.write_text("test-operator-key")
            registry = AgentRegistry(folder / "agents.sqlite3")
            operator = OperatorAuth(token)
            env = {"HOMELAB_COMMANDER_AGENT_GATEWAY_STATE": work,
                   "HOMELAB_COMMANDER_AGENT_INSTALL_ORIGIN": "https://rootine.example",
                   "HOMELAB_COMMANDER_AGENT_BINARY_URL": "https://packages.example/agent",
                   "HOMELAB_COMMANDER_AGENT_BINARY_SHA256": "a" * 64,
                   "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_URL": "https://packages.example/updater",
                   "HOMELAB_COMMANDER_AGENT_UPDATER_BINARY_SHA256": "b" * 64,
                   "HOMELAB_COMMANDER_AGENT_SERVICE_USER": "agent"}
            path = "/operator/host-agents/install"
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                             issue_agent_install=issuer_from_env(env)) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    def call(method, route, *, authorized=False, fields=None):
                        headers = {"Authorization": "Bearer test-operator-key"} if authorized else {}
                        if fields is not None:
                            headers["Content-Type"] = "application/x-www-form-urlencoded"
                        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        try:
                            conn.request(method, route, body=urlencode(fields) if fields else None, headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read().decode(), response.headers
                        finally:
                            conn.close()

                    fields = {"csrf": operator.csrf, "agent_id": "web-agent"}
                    self.assertEqual(call("GET", path)[0], 401)
                    self.assertEqual(call("POST", path, fields=fields)[0], 401)
                    self.assertEqual(call("GET", path, authorized=True)[0], 200)
                    self.assertEqual(call("POST", path, authorized=True, fields=dict(fields, csrf="bad"))[0], 403)
                    self.assertEqual(call("POST", path, authorized=True,
                                          fields=dict(fields, server="https://other.example"))[0], 400)
                    self.assertEqual(call("POST", path, authorized=True,
                                          fields=dict(fields, execution="qemu", guest_id="1; false"))[0], 400)
                    self.assertEqual(call("POST", path, authorized=True,
                                          fields=dict(fields, execution="lxc", guest_id="99"))[0], 400)
                    self.assertEqual(call("POST", path, authorized=True,
                                          fields=dict(fields, execution="direct", guest_id="103"))[0], 400)
                    self.assertEqual(call("POST", path, authorized=True,
                                          fields=dict(fields, execution="qemu"))[0], 400)
                    self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(), [])
                    status, html, headers = call("POST", path, authorized=True, fields=fields)
                    self.assertEqual(status, 200)
                    self.assertIn("<dialog open", html)
                    self.assertIn("agent-install-copy", html)
                    self.assertIn('class="agent-install-dialog"', html)
                    self.assertIn("Copy command</button>", html)
                    self.assertIn("Generating the command alone does not establish a connection.", html)
                    self.assertIn('href="/operator/host-agents">Open Host Agents</a>', html)
                    self.assertIn("https://packages.example/agent", html)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
                    self.assertEqual(registry.db.execute("SELECT agent_id FROM pairing").fetchall(), [("web-agent",)])
                    self.assertNotIn("https://packages.example/agent", call("GET", path, authorized=True)[1])
                    form = call("GET", path, authorized=True)[1]
                    self.assertIn('name="execution"', form)
                    self.assertIn('id="agent-install-qemu" role="note" hidden', form)
                    self.assertIn('id="agent-install-guest-id" name="guest_id"', form)
                    self.assertIn("Set up QEMU Guest Agent", form)
                    self.assertEqual(call("GET", "/operator/host-agents/qemu-guest-agent")[0], 401)
                    self.assertIn("qm agent &lt;VMID&gt; ping", call("GET", "/operator/host-agents/qemu-guest-agent", authorized=True)[1])
                    for mode, prefix, agent in (("qemu", ["qm", "guest", "exec"], "qemu-fixture"),
                                               ("lxc", ["pct", "exec"], "lxc-fixture")):
                        status, result, headers = call("POST", path, authorized=True,
                            fields=dict(fields, agent_id=agent, execution=mode, guest_id="103"))
                        self.assertEqual(status, 200)
                        self.assertIn("Proxmox node hosting the selected guest", result)
                        command = unescape(re.search(r'<textarea[^>]*>(.*?)</textarea>', result, re.S).group(1))
                        args = shlex.split(command)
                        self.assertEqual(args[:-1], prefix + ["103", "--", "/bin/sh", "-c"])
                        self.assertIn("https://packages.example/agent", args[-1])
                        self.assertEqual(headers["Cache-Control"], "no-store")

                finally:
                    server.shutdown()
                    thread.join(3)
                    registry.db.close()
