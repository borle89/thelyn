from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import importlib.util
import os
from urllib.error import HTTPError
from unittest.mock import patch
import threading
import unittest
from urllib.parse import urlencode

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class OpenBaoSettingsTest(unittest.TestCase):
    def actions(self):
        return self.fixture_actions
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bootstrap = WebBootstrap(self.temp.name)
        start = self.bootstrap.initialize()
        self.assertTrue(self.bootstrap.complete_setup(start, "fixture-operator-password", "operator"))
        self.operator = BootstrapOperatorAuth(self.bootstrap)
        self.cookie = self.operator.sessions.begin("operator").split(";", 1)[0]
        self.status = {"enabled": False, "address": "", "mount": "secret", "path": "thelyn", "token_configured": False}
        self.calls = []
        self.secret = "fixture-never-display-openbao-token"
        def save(**fields):
            self.calls.append(("save", fields))
            self.status.update({k:v for k,v in fields.items() if k != "token" and not (k == "ca_certificate" and v is None)})
            if fields.get("token"):
                self.status["token_configured"] = True
            return dict(self.status)
        def test():
            self.calls.append(("test", None))
            return {"ok": True, "message": self.secret}
        def store(reference, value):
            self.calls.append(("store", (reference, value)))
            return {"ok": True, "message": value}
        self.fixture_actions = {"status": lambda: dict(self.status), "save": save, "test": test, "store": store}
        self.server = make_server("127.0.0.1", 0, {"operations": []}, operator=self.operator,
            bootstrap=self.bootstrap, catalog_reader=lambda: {"operations": []},
            openbao_actions=self.actions())
        t = threading.Thread(target=self.server.serve_forever)
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(t.join, 3)
        self.addCleanup(self.server.shutdown)

    def call(self, path, form=None, *, auth=True):
        headers = {"Accept":"text/html", "Sec-Fetch-Mode":"navigate","Sec-Fetch-Dest":"document"}
        if auth:
            headers["Cookie"] = self.cookie
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)) as conn:
            conn.request("GET" if form is None else "POST", path, urlencode(form) if form is not None else None, headers)
            reply = conn.getresponse()
            return reply.status, reply.read().decode(), dict(reply.getheaders())

    def test_setup_test_store_and_keep_token(self):
        path = "/operator/mcp-settings"
        status, html, _ = self.call(path)
        self.assertEqual(status, 200)
        self.assertIn('id="credential-storage"', html)
        self.assertIn('<option value="0" selected>', html)
        self.assertIn('type="password" name="token"', html)
        self.assertIn('name="ca_certificate"', html)
        self.assertIn("reverse proxy", html)
        form = {"csrf": self.operator.csrf, "enabled": "1", "address": "https://bao.example.invalid", "mount": "kv", "path": "thelyn", "token": self.secret}
        status, _, headers = self.call(path+"/openbao", form)
        self.assertEqual(status,303)
        self.assertEqual(headers["Location"], path+"#credential-storage")
        self.assertEqual(self.calls[-1][1]["token"], self.secret)
        form["ca_certificate"] = "mock-public-certificate"
        self.assertEqual(self.call(path+"/openbao", form)[0], 303)
        self.assertEqual(self.calls[-1][1]["ca_certificate"], "mock-public-certificate")
        status, html, _ = self.call(path)
        self.assertEqual(status,200)
        self.assertNotIn(self.secret, html)
        self.assertIn("mock-public-certificate", html)
        self.assertIn('<option value="1" selected>', html)
        self.assertIn("Token configured", html)
        form["token"]=""
        self.assertEqual(self.call(path+"/openbao", form)[0],303)
        self.assertIsNone(self.calls[-1][1]["token"])
        status, html, _ = self.call(path+"/openbao/test", {"csrf": self.operator.csrf})
        self.assertEqual(status,200)
        self.assertIn("Connection successful", html)
        self.assertNotIn(self.secret, html)
        status, html, _ = self.call(path+"/openbao/store", {"csrf":self.operator.csrf, "reference":"proxmox-demo", "value":"fixture-stored-secret"})
        self.assertEqual(status,200)
        self.assertIn("Credential stored",html)
        self.assertNotIn("fixture-stored-secret",html)
        self.assertEqual(self.calls[-1],("store",("proxmox-demo","fixture-stored-secret")))

    def test_storage_selection_and_local_save_preserve_openbao(self):
        path = "/operator/mcp-settings"
        route = path + "/openbao"
        status, html, headers = self.call(path)
        self.assertEqual(status, 200)
        self.assertIn('data-credential-internal', html)
        self.assertIn('data-credential-openbao data-credential-fields', html)
        self.assertIn("protected credential files", html)
        self.assertIn("encrypted KV v2 store", html)
        self.assertIn('src="/credential-storage.js"', html)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn(f'action="{route}/test"', html)
        self.assertNotIn(f'action="{route}/store"', html)
        _, script, _ = self.call("/credential-storage.js")
        self.assertIn("select.addEventListener('change', sync)", script)
        self.assertIn("field.disabled = !external", script)
        _, css, _ = self.call("/style.css")
        self.assertIn('option[value="0"]:checked) .credential-openbao', css)
        self.assertIn('option[value="1"]:checked) .credential-internal', css)
        form = {"csrf": self.operator.csrf, "enabled": "1", "address": "https://bao.example.invalid",
                "mount": "kv", "path": "thelyn", "token": self.secret}
        self.assertEqual(self.call(route, form)[0], 303)
        _, html, _ = self.call(path)
        self.assertIn(f'action="{route}/test"', html)
        self.assertIn(f'action="{route}/store"', html)
        self.assertEqual(self.call(route, {"csrf": self.operator.csrf, "enabled": "0"})[0], 303)
        _, html, _ = self.call(path)
        self.assertIn('<option value="0" selected>', html)
        self.assertIn("https://bao.example.invalid", html)
        self.assertIn("Token configured", html)
        self.assertNotIn(f'action="{route}/test"', html)
        self.assertNotIn(f'action="{route}/store"', html)
        self.assertNotIn(self.secret, html)
        self.assertEqual(self.call(route, {"csrf": self.operator.csrf, "enabled": "1"})[0], 400)
        form["token"] = ""
        self.assertEqual(self.call(route, form)[0], 303)
        _, html, _ = self.call(path)
        self.assertIn("Token configured", html)

    def test_unauthenticated_and_csrf_not_forwarded(self):
        route="/operator/mcp-settings/openbao/test"
        self.assertNotEqual(self.call(route, {"csrf": self.operator.csrf}, auth=False)[0],200)
        self.assertEqual(self.call(route, {"csrf":"invalid"})[0],403)
        self.assertFalse(self.calls)



@unittest.skipUnless(importlib.util.find_spec("homelab_commander.openbao_settings"), "requires optional OpenBao backend draft")
class OpenBaoCombinedTest(OpenBaoSettingsTest):
    def actions(self):
        from homelab_commander.openbao_settings import actions
        self.env = {"HOMELAB_COMMANDER_TARGET_PROFILES_DIR": self.temp.name}
        return actions(self.env)

    def test_setup_test_store_and_keep_token(self):
        from homelab_commander.credentials import resolve_token
        base = "/operator/mcp-settings"
        route = "kv/data/thelyn/proxmox-demo"
        state = {}
        def request(config, actual_route, payload=None):
            self.assertEqual(config["token"], self.secret)
            if actual_route == "sys/capabilities-self":
                return {"data": {payload["paths"][0]: ["read", "create", "update"]}}
            self.assertEqual(actual_route, route)
            if payload is None:
                if not state:
                    raise HTTPError("https://bao.example.invalid", 404, "not found", {}, None)
                return {"data": {"data": dict(state["data"]), "metadata": {"version": state["version"]}}}
            self.assertEqual(payload["options"]["cas"], state.get("version", 0))
            state.update(data=payload["data"], version=state.get("version", 0)+1)
            return {}
        with patch("homelab_commander.openbao_settings._request", side_effect=request), patch.dict(os.environ, self.env, clear=True):
            status, html, _ = self.call(base)
            self.assertEqual(status, 200)
            self.assertIn('<option value="0" selected>', html)
            form = {"csrf": self.operator.csrf, "enabled": "1", "address": "https://bao.example.invalid", "mount": "kv", "path": "thelyn", "token": self.secret}
            self.assertEqual(self.call(base+"/openbao", form)[0], 303)
            form["token"]=""
            self.assertEqual(self.call(base+"/openbao", form)[0], 303)
            status, html, _ = self.call(base+"/openbao/test", {"csrf":self.operator.csrf})
            self.assertEqual(status, 200)
            self.assertIn("Connection successful", html)
            self.assertNotIn(self.secret, html)
            for value in ("fixture-credential-one", "fixture-credential-two"):
                status, html, _ = self.call(base+"/openbao/store", {"csrf":self.operator.csrf,"reference":"proxmox-demo","value":value})
                self.assertEqual(status,200)
                self.assertIn("Credential stored", html)
                self.assertNotIn(value, html)
                self.assertEqual(resolve_token("proxmox-demo"), value)
            self.assertEqual(state["version"], 2)
