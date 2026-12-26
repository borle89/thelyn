import base64
from contextlib import closing
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
import sqlite3
import threading
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from homelab_commander.web_bootstrap import BOOTSTRAP_SECONDS, WebBootstrap
from homelab_commander.web_local_session import LocalSessions, IDLE_SECONDS
from homelab_commander.web_oidc import WebOIDC, FLOW_COOKIE, OIDCError
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class AccountStateTest(unittest.TestCase):
    def test_expiry_selected_username_and_legacy_migration(self):
        ticks = [1000]
        with TemporaryDirectory() as work:
            store = WebBootstrap(work, clock=lambda: ticks[0])
            first = store.initialize()
            self.assertIsNone(store.initialize())
            ticks[0] += BOOTSTRAP_SECONDS
            self.assertFalse(store.complete_setup(first, "new-password", "Gregor"))
            fresh = store.initialize()
            self.assertNotEqual(first, fresh)
            self.assertFalse(store.complete_setup(first, "new-password", "Gregor"))
            self.assertTrue(store.complete_setup(fresh, "new-password", "Gregor"))
            self.assertEqual(store.username(), "Gregor")
            self.assertFalse(store.verify_operator("new-password", "operator"))
            self.assertTrue(store.verify_operator("new-password", "Gregor"))
            self.assertIsNone(store.initialize())
            self.assertTrue(store.link_oidc("https://id.example", "subject-one"))
            self.assertFalse(store.link_oidc("https://id.example", "subject-two"))
            self.assertFalse(store.link_oidc("https://other.example", "subject-one"))
            self.assertEqual(WebBootstrap(work).oidc_identity(), ("https://id.example", "subject-one"))

        with TemporaryDirectory() as work:
            old = WebBootstrap(work)
            first = old.initialize()
            self.assertTrue(old.complete_setup(first, "legacy-password"))
            # Reconstruct the prior schema with the committed password hash.
            with sqlite3.connect(old.database) as db:
                db.execute("ALTER TABLE web_operator RENAME TO new_store")
                db.execute("CREATE TABLE web_operator(id INTEGER PRIMARY KEY, stage TEXT NOT NULL, salt BLOB NOT NULL, digest BLOB NOT NULL)")
                db.execute("INSERT INTO web_operator SELECT id,stage,salt,digest FROM new_store")
                db.execute("DROP TABLE new_store")
            migrated = WebBootstrap(work)
            self.assertEqual(migrated.state(), "ready")
            self.assertEqual(migrated.username(), "operator")
            self.assertTrue(migrated.verify_operator("legacy-password", "operator"))
            self.assertIsNone(migrated.initialize())

    def test_idle_renewal_and_remember_cookie(self):
        ticks = [1000]
        sessions = LocalSessions(clock=lambda: ticks[0])
        cookie = sessions.begin("Gregor")
        self.assertNotIn("Max-Age", cookie)
        header = [cookie.partition(";")[0]]
        ticks[0] += IDLE_SECONDS - 1
        self.assertEqual(sessions.username(header), "Gregor")
        ticks[0] += IDLE_SECONDS - 1
        self.assertEqual(sessions.username(header), "Gregor")
        ticks[0] += IDLE_SECONDS
        self.assertIsNone(sessions.username(header))
        cookie = sessions.begin("Gregor", True)
        self.assertIn("Max-Age=", cookie)
        header = [cookie.partition(";")[0]]
        sessions.logout(header)
        self.assertIsNone(sessions.username(header))


class AccountBrowserTest(unittest.TestCase):
    def test_pwa_background_assets_do_not_extend_idle_session(self):
        ticks = [1000]
        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            self.assertTrue(store.complete_setup(store.initialize(), "personal-password", "Gregor"))
            operator = BootstrapOperatorAuth(store)
            operator.sessions = LocalSessions(clock=lambda: ticks[0])
            cookie = operator.sessions.begin("Gregor").partition(";")[0]
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, bootstrap=store) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                def call(method, path):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as c:
                        c.request(method, path, headers={"Cookie": cookie})
                        r = c.getresponse()
                        r.read()
                        return r.status
                try:
                    ticks[0] += IDLE_SECONDS - 1
                    for method in ("GET", "HEAD"):
                        for path in ("/service-worker.js", "/manifest.webmanifest", "/pwa/icon-192.png",
                                     "/style.css", "/theme.js", "/navigation.js", "/health"):
                            self.assertEqual(call(method, path), 200, (method, path))
                    ticks[0] += 1
                    self.assertEqual(call("GET", "/operator/audit"), 401)
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_first_setup_enters_ui_and_native_login(self):
        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            first = store.initialize()
            operator = BootstrapOperatorAuth(store)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator, bootstrap=store) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                def call(path, fields=None, cookie=None):
                    headers = {}
                    if cookie:
                        headers["Cookie"] = cookie
                    if fields is not None:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as c:
                        c.request("POST" if fields is not None else "GET", path,
                                  urlencode(fields) if fields is not None else None, headers)
                        r = c.getresponse()
                        return r.status, r.read().decode(), dict(r.getheaders())
                try:
                    self.assertIn('name="username" value="Admin"', call("/setup")[1])
                    form = {"username": "Gregor", "start": first, "new": "personal-password",
                            "repeat": "personal-password", "csrf": operator.setup_csrf}
                    status, _, headers = call("/setup", form)
                    self.assertEqual(status, 303)
                    cookie = headers["Set-Cookie"].partition(";")[0]
                    self.assertIn("Gregor", call("/", cookie=cookie)[1])
                    self.assertEqual(call("/operator/audit", cookie=cookie)[0], 200)
                    self.assertEqual(call("/setup", form)[0], 403)
                    self.assertEqual(call("/logout", {"csrf": operator.csrf}, cookie)[0], 303)
                    self.assertEqual(call("/operator/audit", cookie=cookie)[0], 401)
                    self.assertIn("Remember me", call("/login")[1])
                    login = {"csrf": operator.setup_csrf, "username": "Gregor", "password": "personal-password", "remember": "1"}
                    for wrong in (dict(login, username="unknown-user"), dict(login, password="wrong-password")):
                        status, body, headers = call("/login", wrong)
                        self.assertEqual(status, 403)
                        self.assertTrue(headers["Content-Type"].startswith("text/html"))
                        self.assertNotIn("Set-Cookie", headers)
                        self.assertIn('class="login-error" role="alert">Incorrect username or password.', body)
                        self.assertLess(body.index('class="login-error"'), body.index('name="username"'))
                        self.assertIn('name="password"', body)
                        self.assertIn('name="remember"', body)
                        self.assertNotIn("wrong-password", body)
                        self.assertNotIn("unknown-user", body)
                        self.assertNotIn("personal-password", body)
                        self.assertNotIn("Request rejected", body)
                    status, body, _ = call("/login", dict(login, password="wrong-password"), "commander_web_lang=de")
                    self.assertEqual(status, 403)
                    self.assertIn('role="alert">Benutzername oder Passwort falsch.', body)
                    status, body, headers = call("/login", dict(login, csrf="invalid"))
                    self.assertEqual(status, 403)
                    self.assertNotIn("login-error", body)
                    self.assertNotIn("Set-Cookie", headers)
                    self.assertNotIn("login-error", call("/login")[1])
                    status, _, headers = call("/login", login)
                    self.assertEqual(status, 303)
                    self.assertIn("Max-Age=", headers["Set-Cookie"])
                    cookie = headers["Set-Cookie"].partition(";")[0]
                    self.assertEqual(call("/operator/audit", cookie=cookie)[0], 200)
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_explicit_oidc_link_uses_verified_identity(self):
        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            self.assertTrue(store.complete_setup(store.initialize(), "password", "Gregor"))
            issuer = "https://id.example"
            claim_subject = ["subject-a"]

            def provider(url, fields=None, credentials=None):
                if url.endswith("/.well-known/openid-configuration"):
                    return {"issuer": issuer, "authorization_endpoint": issuer+"/auth",
                            "token_endpoint": issuer+"/token", "jwks_uri": issuer+"/keys"}
                if url.endswith("/token"):
                    return {"id_token": "fixture"}
                return {}
            def claims(*_):
                return {"iss": issuer, "sub": claim_subject[0], "preferred_username": "untrusted-display"}
            oidc = WebOIDC(issuer, "fixture", "", "https://commander.example/oidc/callback",
                           request=provider, validate=claims, account=store)
            with self.assertRaises(OIDCError):
                oidc.begin()
            def start(link=False):
                url, flow_cookie = oidc.begin(link=link)
                flow = flow_cookie.split("=", 1)[1].partition(";")[0]
                state = parse_qs(urlsplit(url).query)["state"][0]
                return flow, state
            flow, state = start(True)
            with self.assertRaises(OIDCError):
                oidc.finish(flow, state, "code", allow_link=False)
            self.assertIsNone(store.oidc_identity())
            flow, state = start(True)
            session = oidc.finish(flow, state, "code", allow_link=True)
            self.assertEqual(store.oidc_identity(), (issuer, "subject-a"))
            self.assertTrue(oidc.valid([session.partition(";")[0]]))
            self.assertEqual(store.username(), "Gregor")
            flow, state = start()
            claim_subject[0] = "subject-b"
            with self.assertRaises(OIDCError):
                oidc.finish(flow, state, "code")
            claim_subject[0] = "subject-a"
            flow, state = start()
            self.assertTrue(oidc.valid([oidc.finish(flow, state, "code").partition(";")[0]]))

    def test_browser_oidc_link_and_alternative_login(self):
        with TemporaryDirectory() as work:
            store = WebBootstrap(work)
            self.assertTrue(store.complete_setup(store.initialize(), "password", "Gregor"))
            operator = BootstrapOperatorAuth(store)
            issuer = "https://id.example"
            def provider(url, fields=None, credentials=None):
                if url.endswith("/.well-known/openid-configuration"):
                    return {"issuer": issuer, "authorization_endpoint": issuer+"/auth",
                            "token_endpoint": issuer+"/token", "jwks_uri": issuer+"/keys"}
                if url.endswith("/token"):
                    return {"id_token": "fixture"}
                return {}
            oidc = WebOIDC(issuer, "fixture", "", "https://commander.example/oidc/callback",
                           request=provider, validate=lambda *_: {"iss": issuer, "sub": "verified-subject"},
                           account=store)
            with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                             bootstrap=store, oidc=oidc) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                def call(path, fields=None, cookie=None):
                    headers = {}
                    if cookie:
                        headers["Cookie"] = cookie
                    if fields is not None:
                        headers["Content-Type"] = "application/x-www-form-urlencoded"
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as c:
                        c.request("POST" if fields is not None else "GET", path,
                                  urlencode(fields) if fields is not None else None, headers)
                        r = c.getresponse()
                        return r.status, r.read().decode(), r.getheaders()
                def get_header(headers, key):
                    return next(v for k, v in headers if k == key)
                def get_flow(headers):
                    target = get_header(headers, "Location")
                    state = parse_qs(urlsplit(target).query)["state"][0]
                    flow = get_header(headers, "Set-Cookie").partition(";")[0]
                    return "/oidc/callback?"+urlencode({"state": state, "code": "fixture"}), flow
                try:
                    self.assertEqual(call("/oidc/login")[0], 403)
                    status, _, headers = call("/login", {"csrf": operator.setup_csrf,
                                                        "username": "Gregor", "password": "password"})
                    self.assertEqual(status, 303)
                    local = get_header(headers, "Set-Cookie").partition(";")[0]
                    self.assertEqual(call("/operator/oidc/link", {"csrf": "wrong"}, local)[0], 403)
                    self.assertEqual(call("/operator/oidc/link", {"csrf": operator.csrf})[0], 401)
                    status, _, headers = call("/operator/oidc/link", {"csrf": operator.csrf}, local)
                    self.assertEqual(status, 303)
                    callback, flow = get_flow(headers)
                    self.assertEqual(call(callback, cookie=flow)[0], 403)
                    self.assertIsNone(store.oidc_identity())
                    status, _, headers = call("/operator/oidc/link", {"csrf": operator.csrf}, local)
                    self.assertEqual(status, 303)
                    callback, flow = get_flow(headers)
                    status, _, headers = call(callback, cookie=local+"; "+flow)
                    self.assertEqual(status, 303)
                    self.assertEqual(store.oidc_identity(), (issuer, "verified-subject"))
                    self.assertEqual(store.username(), "Gregor")
                    # Once linked, a new browser uses just Pocket ID.
                    status, _, headers = call("/oidc/login")
                    self.assertEqual(status, 303)
                    callback, flow = get_flow(headers)
                    status, _, headers = call(callback, cookie=flow)
                    self.assertEqual(status, 303)
                    session = next(v.partition(";")[0] for k, v in headers
                                   if k == "Set-Cookie" and v.startswith("__Host-commander_web="))
                    self.assertEqual(call("/operator/audit", cookie=session)[0], 200)
                    self.assertIn("Gregor", call("/", cookie=session)[1])
                finally:
                    server.shutdown()
                    thread.join(3)
