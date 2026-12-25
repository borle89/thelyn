"""Browser session expiry returns to existing login without changing API auth."""
from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import base64
import shutil
import subprocess
import threading
import time
import unittest
from urllib.parse import urlencode

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_local_session import LocalSessions, IDLE_SECONDS
from homelab_commander.web_oidc import WebOIDC, SESSION_COOKIE, SESSION_SECONDS
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class BrowserSessionExpiryTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = WebBootstrap(self.temp.name)
        start = self.store.initialize()
        self.operator = BootstrapOperatorAuth(self.store)
        self.now = 100.0
        self.operator.sessions = LocalSessions(clock=lambda: self.now)
        self.password = "fixture-browser-password"
        self.issuer = "https://identity.example.invalid"
        self.oidc = WebOIDC(self.issuer, "fixture-web", "fixture-subject",
                           "https://mcp.example.invalid/oidc/callback", account=self.store)
        # Disallow real provider calls: this exercise concerns existing sessions only.
        self.oidc.request = lambda *a, **k: self.fail("unexpected Pocket ID network call")
        self.server = make_server("127.0.0.1", 0, {"operations": []},
                                  operator=self.operator, bootstrap=self.store, oidc=self.oidc,
                                  catalog_reader=lambda: {"operations": []})
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        result = self.call("/setup", form={"start": start, "new": self.password, "repeat": self.password,
                                          "csrf": self.operator.setup_csrf})
        self.assertEqual(result[0], 303)

    def call(self, path, *, cookie=None, browser=False, form=None, authorization=None, fetch=False):
        headers = {}
        if browser:
            headers.update({"Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        if fetch:
            headers.update({"Accept": "*/*", "Sec-Fetch-Mode": "same-origin", "Sec-Fetch-Dest": "empty"})
        if cookie:
            headers["Cookie"] = cookie
        if authorization:
            headers["Authorization"] = authorization
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)) as conn:
            conn.request("GET" if form is None else "POST", path,
                         urlencode(form) if form is not None else None, headers)
            reply = conn.getresponse()
            return reply.status, reply.read().decode(), dict(reply.getheaders())

    def login(self, *, remember=False):
        form = {"csrf": self.operator.setup_csrf, "username": "operator", "password": self.password}
        if remember:
            form["remember"] = "1"
        status, _, headers = self.call("/login", browser=True, form=form)
        self.assertEqual((status, headers["Location"]), (303, "/"))
        cookie = headers["Set-Cookie"]
        self.assertEqual("Max-Age=" in cookie, remember)
        return cookie.split(";", 1)[0]

    def test_idle_status_does_not_extend_session_and_navigation_redirects(self):
        session = self.login()
        status, page, headers = self.call("/operator/mcp-settings", cookie=session, browser=True)
        self.assertEqual(status, 200)
        self.assertIn('data-session-login="/login"', page)
        status, alias, _ = self.call("/operator/settings", cookie=session, browser=True)
        self.assertEqual(status, 200)
        self.assertIn('id="endpoint-settings"', alias)
        self.assertNotIn('href="/operator/settings"', alias)
        self.assertIn('src="/session-watch.js"', page)
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(self.call("/session-watch.js", cookie=session)[0], 200)
        self.now += IDLE_SECONDS - 1
        status, body, headers = self.call("/operator/session-status", cookie=session, fetch=True)
        self.assertEqual((status, body), (204, ""))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.now += 2
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 401)
        status, _, headers = self.call("/operator/mcp-settings", cookie=session, browser=True)
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        status, _, headers = self.call("/", cookie=session, browser=True)
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        self.assertEqual(self.call("/operator/mcp-settings", cookie=session)[0], 401)
        self.assertEqual(self.call("/operator/mcp-settings", cookie=session, fetch=True)[0], 401)
        self.assertEqual(self.call("/operator/mcp-settings", cookie=session, browser=True,
                                   authorization="Bearer invalid")[0], 401)
        self.assertEqual(self.call("/api/read?operation=unknown&parameters=%7B%7D",
                                   cookie=session, browser=True)[0], 401)
        self.assertEqual(self.call("/operator/history?format=json", cookie=session, browser=True)[0], 401)
        status, _, headers = self.call("/logout", form={"csrf": self.operator.csrf},
                                       cookie=session, browser=True)
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        status, login, _ = self.call("/login", cookie=session, browser=True)
        self.assertEqual(status, 200)
        self.assertNotIn("session-watch.js", login)
        self.assertIn('class="remember-session"><input type="checkbox" name="remember" value="1"><span>Remember me</span>', login)
        german = self.call("/login", cookie=session + "; commander_web_lang=de", browser=True)[1]
        self.assertIn("<span>Angemeldet bleiben</span>", german)
        css = self.call("/style.css")[1]
        self.assertIn("form .remember-session { display:flex; align-items:center", css)
        self.assertIn('form .remember-session input[type="checkbox"] { display:inline-block; flex:none; width:auto;', css)

    def test_logout_remembered_session_and_basic_authorization(self):
        session = self.login(remember=True)
        self.now += IDLE_SECONDS + 1
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 204)
        self.now += SESSION_SECONDS - IDLE_SECONDS
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 401)
        session = self.login()
        status, _, headers = self.call("/logout", form={"csrf": self.operator.csrf},
                                       cookie=session, browser=True)
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 401)
        basic = "Basic " + base64.b64encode(("operator:" + self.password).encode()).decode()
        status, page, _ = self.call("/operator/mcp-settings", authorization=basic)
        self.assertEqual(status, 200)
        self.assertNotIn("session-watch.js", page)
        self.assertEqual(self.call("/operator/session-status", authorization=basic)[0], 401)

    def test_oidc_session_expiry_uses_existing_login_choice(self):
        self.assertTrue(self.store.link_oidc(self.issuer, "fixture-subject"))
        token = "fixture-existing-oidc-session"
        self.oidc.sessions[token] = (time.monotonic() + 30,)
        session = f"{SESSION_COOKIE}={token}"
        status, page, _ = self.call("/operator/mcp-settings", cookie=session, browser=True)
        self.assertEqual(status, 200)
        self.assertIn('data-session-login="/login"', page)
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 204)
        self.oidc.sessions[token] = (time.monotonic() - 1,)
        self.assertEqual(self.call("/operator/session-status", cookie=session, fetch=True)[0], 401)
        status, _, headers = self.call("/operator/mcp-settings", cookie=session, browser=True)
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        status, login, _ = self.call("/login", cookie=session, browser=True)
        self.assertEqual(status, 200)
        self.assertIn('href="/oidc/login"', login)

    @unittest.skipUnless(shutil.which("node"), "optional Node browser-script fixture")
    def test_served_watcher_only_redirects_for_expired_status(self):
        status, script, _ = self.call("/session-watch.js")
        self.assertEqual(status, 200)
        harness = r"""
const assert = require('assert');
const vm = require('vm');
const fs = require('fs');
const callbacks = {};
let calls = 0, mode = 204, redirect = null, interval = null;
global.document = {
  body: {dataset: {sessionLogin: '/login'}},
  visibilityState: 'visible',
  addEventListener: (name, fn) => {callbacks[name] = fn;}
};
global.window = {
  fetch: async (url, opts) => {
    calls++;
    assert.strictEqual(url, '/operator/session-status');
    assert.strictEqual(opts.credentials, 'same-origin');
    assert.strictEqual(opts.cache, 'no-store');
    if (mode === 'network') throw new Error('offline');
    return {status: mode};
  },
  location: {replace: path => {redirect = path;}},
  setInterval: (fn, ms) => { interval = fn; assert.strictEqual(ms, 30000); },
  addEventListener: (name, fn) => {callbacks[name] = fn;}
};
vm.runInThisContext(fs.readFileSync(0, 'utf8'));
(async () => {
  await callbacks.pageshow();
  assert.strictEqual(redirect, null);
  mode = 'network';
  await interval();
  assert.strictEqual(redirect, null);
  document.visibilityState = 'hidden';
  const before = calls;
  await interval();
  assert.strictEqual(calls, before);
  document.visibilityState = 'visible';
  mode = 401;
  await callbacks.visibilitychange();
  assert.strictEqual(redirect, '/login');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", harness], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
