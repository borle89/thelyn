import http.client
import threading
import unittest
import shutil
import subprocess
from pathlib import Path

from homelab_commander.web_ui import make_server


class Operator:
    csrf = "web-shell-fixture"

    def valid(self, values):
        return False


class Bootstrap:
    def state(self):
        return "ready"


class OIDC:
    issuer = "https://id.example.test"

    def valid(self, values):
        return values == ["fixture=logged-in"]

    def finish(self, flow, state, code):
        if (flow, state, code) != ("flow", "state", "code"):
            raise ValueError("fixture")
        return "fixture=logged-in; Path=/; Secure; HttpOnly"


class WebShellTests(unittest.TestCase):
    def setUp(self):
        self.server = make_server("127.0.0.1", 0, {"operations": []}, operator=Operator(),
                                  bootstrap=Bootstrap(), oidc=OIDC(),
                                  agent_overview=lambda: {"release_status":"fresh","items": []})
        t = threading.Thread(target=self.server.serve_forever)
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(t.join, 3)
        self.addCleanup(self.server.shutdown)

    def get(self, route, cookie=None):
        h = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            h.request("GET", route, headers={"Cookie": cookie} if cookie else {})
            r = h.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode()
        finally:
            h.close()

    def test_branding_is_localized_and_favicon_is_independent(self):
        for cookie in (None, "fixture=logged-in"):
            code, headers, body = self.get("/", cookie)
            self.assertEqual(code, 200)
            self.assertIn("<strong>thelyn</strong>", body)
            self.assertIn("Infrastructure Operations", body)
            self.assertIn('/favicon.svg', body)
            self.assertIn('class="brand-accent"', body)
            self.assertIn('class="brand-ink"', body)
            self.assertIn('data-theme="dark"', body)
            self.assertIn('src="/theme.js"', body)
            self.assertIn('id="thelyn-theme"', body)
        code, headers, body = self.get("/favicon.svg")
        self.assertEqual(code, 200)
        self.assertIn("image/svg+xml", headers["Content-Type"])
        self.assertIn("#1ad8c4", body)
        self.assertNotIn("<style", body)
        code,headers,dark=self.get("/favicon-dark.svg")
        self.assertEqual(code,200)
        self.assertIn("#3ad0cb",dark)
        self.assertNotIn("<style",dark)
        self.assertIn("<circle", body)
        self.assertNotIn("M11 45 H33", body)
        from homelab_commander import web_shell
        de = web_shell.page("Start", "", language="de", translate=lambda en, de: de)
        self.assertIn("Infrastruktur im Griff", de)
        self.assertNotIn("Infrastructure Operations", de)

    def test_theme_default_and_localized_choice_on_setup(self):
        from homelab_commander import web_shell
        setup=web_shell.page("Ersteinrichtung", "Fixture", language="de", translate=lambda en,de:de, setup=True)
        self.assertIn('data-theme="dark"', setup)
        self.assertIn('<option value="dark" selected>Dunkel</option>', setup)
        self.assertIn('<option value="light">Hell</option>', setup)
        self.assertIn('aria-hidden="true"',setup)
        code,headers,js=self.get("/theme.js")
        self.assertEqual(code,200)
        self.assertIn("javascript",headers["Content-Type"])
        self.assertIn("localStorage.setItem",js)
        self.assertIn("localStorage.getItem",js)
        if shutil.which("node"):
            result=subprocess.run(["node",str(Path(__file__).with_name("web_theme_fixture.js"))],
                                  input=js,text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_return_to_dashboard_after_login(self):
        from homelab_commander.web_oidc import FLOW_COOKIE
        code, headers, _ = self.get("/oidc/callback?state=state&code=code", FLOW_COOKIE+"=flow")
        self.assertEqual(code, 303)
        self.assertEqual(headers["Location"], "/")
        signed_out = self.get("/")[2]
        signed_in = self.get("/", "fixture=logged-in")[2]
        self.assertIn("Sign in with Pocket ID", signed_out)
        self.assertNotIn("Sign in with Pocket ID", signed_in)
        self.assertIn("Signed in", signed_in)
        self.assertNotIn("separate sign-in", signed_in)

    def test_collapsible_menu_and_agent_page_keep_current_login(self):
        code, headers, body = self.get("/operator/host-agents", "fixture=logged-in")
        self.assertEqual(code, 200)
        for link in ("/operator/host-agents", "/operator/connections/ssh", "/operator/connections/external-mcp", "/operator/connections/apis", "/webhooks", "/operator/mcp-settings", "/inventory"):
            self.assertIn(f'href="{link}', body)
        self.assertNotIn('href="/operator/settings"', body)
        self.assertEqual(self.get("/operator/settings", "fixture=logged-in")[0],200)
        self.assertIn('<svg', body)
        self.assertIn('aria-controls="primary-navigation"', body)
        self.assertIn('src="/navigation.js"', body)
        self.assertEqual(self.get("/operator/host-agents")[0], 401)
        self.assertEqual(self.get("/operator/mcp-connections", "fixture=logged-in")[0], 404)
        code, _, connections = self.get("/operator/mcp-settings", "fixture=logged-in")
        self.assertEqual(code, 200)
        self.assertNotIn('action="/api/read"', connections)
        self.assertNotIn('href="/mcp"', connections)
        self.assertEqual(self.get("/mcp", "fixture=logged-in")[0], 404)


class ConnectedInventoryTests(unittest.TestCase):
    def setUp(self):
        self.server = make_server("127.0.0.1", 0, {"operations": []}, operator=Operator(),
                                  bootstrap=Bootstrap(), oidc=OIDC(),
                                  agent_overview=lambda: {"release_status":"fresh","items": []},
                                  catalog_reader=lambda: {"operations": [
                                      {"id": "infrascan.snapshot", "tool": "operation_query",
                                       "read_only": True, "web_read": True}]},
                                  read=lambda args: {"sources": [{"source":"proxmox.guests", "target":"test-node",
                                      "status":"complete", "items":[{"id":"vm102","name":"Existing VM","state":"running"}]}]})
        t = threading.Thread(target=self.server.serve_forever)
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(t.join, 3)
        self.addCleanup(self.server.shutdown)

    get = WebShellTests.get
    tearDown = WebShellTests.tearDown

    def test_inventory_reads_connected_core_after_existing_login(self):
        self.assertEqual(self.get("/inventory")[0], 401)
        code, _, body = self.get("/inventory", "fixture=logged-in")
        self.assertEqual(code, 200)
        self.assertIn("Existing VM", body)
        self.assertIn("test-node", body)
