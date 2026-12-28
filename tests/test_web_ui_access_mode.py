"""Native access mode, including browser cookie policy on real listeners."""
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request
from urllib.error import HTTPError
import socket
import ssl
import subprocess
import threading
import unittest

from homelab_commander.web_bootstrap import WebBootstrap
from homelab_commander.web_local_session import LocalSessions, LOCAL_COOKIE, HTTP_LOCAL_COOKIE
from homelab_commander.web_oidc import SESSION_SECONDS
from homelab_commander.web_ui import BootstrapOperatorAuth, make_server


class AccessModeTest(unittest.TestCase):
    def test_persistence_mode_isolation_and_expiry(self):
        with TemporaryDirectory() as directory:
            now = [1000.0]
            store = WebBootstrap(directory, clock=lambda: now[0])
            self.assertTrue(store.complete_setup(store.initialize(), "fixture-password"))
            http = LocalSessions(store=store, mode="http")
            https = LocalSessions(store=store)
            for mode, sessions in (("http", http), ("https", https)):
                for remember in (False, True):
                    issued = sessions.begin("operator", remember)
                    for attribute in ("Path=/", "HttpOnly", "SameSite=Lax"):
                        self.assertIn(attribute, issued)
                    self.assertEqual("; Secure" in issued, mode == "https")
                    self.assertEqual("Max-Age=" in issued, remember)
                    cleared = sessions.logout([issued.split(";", 1)[0]])
                    self.assertIn("Max-Age=0", cleared)
                    self.assertEqual("; Secure" in cleared, mode == "https")
            h = http.begin("operator", True).split(";", 1)[0]
            s = https.begin("operator", True).split(";", 1)[0]
            self.assertEqual(LocalSessions(store=store, mode="http").username([h]), "operator")
            self.assertEqual(LocalSessions(store=store).username([s]), "operator")
            self.assertIsNone(https.username([LOCAL_COOKIE + "=" + h.split("=", 1)[1]]))
            self.assertIsNone(http.username([HTTP_LOCAL_COOKIE + "=" + s.split("=", 1)[1]]))
            self.assertEqual(http.username([h + "; " + s]), "operator")
            self.assertEqual(https.username([h + "; " + s]), "operator")
            legacy = "legacy_token-123"
            store.remember_session(legacy, "operator", SESSION_SECONDS)
            self.assertEqual(https.username([LOCAL_COOKIE + "=" + legacy]), "operator")
            self.assertIsNone(http.username([HTTP_LOCAL_COOKIE + "=" + legacy]))
            now[0] += SESSION_SECONDS
            self.assertIsNone(http.username([h]))
            self.assertIsNone(https.username([s]))
            with self.assertRaises(ValueError):
                LocalSessions(mode="both")

    def test_browser_cookie_jar_direct_http_and_https(self):
        try:
            addresses = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            host = next(a[4][0] for a in addresses if not a[4][0].startswith("127."))
        except (OSError, StopIteration):
            self.skipTest("no non-loopback IPv4 address available")
        with TemporaryDirectory() as directory:
            cert, key = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            try:
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=test.invalid"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (FileNotFoundError, subprocess.CalledProcessError):
                self.skipTest("openssl unavailable for test TLS certificate")
            for mode in ("http", "https"):
                with self.subTest(mode=mode):
                    state = Path(directory) / mode
                    store = WebBootstrap(state)
                    initial = store.initialize()
                    auth = BootstrapOperatorAuth(store, access_mode=mode)
                    try:
                        server = make_server(host, 0, {"operations": []}, operator=auth, bootstrap=store, catalog_reader=lambda: {"operations": []})
                    except PermissionError:
                        self.skipTest("sandbox denies TCP listeners; run this test on the host")
                    if mode == "https":
                        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                        ctx.load_cert_chain(cert, key)
                        server.socket = ctx.wrap_socket(server.socket, server_side=True)
                    thread = threading.Thread(target=server.serve_forever)
                    thread.start()
                    try:
                        jar = CookieJar()
                        opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar), HTTPSHandler(context=ssl._create_unverified_context()))
                        base = f"{mode}://{host}:{server.server_port}"
                        def fetch(path, form=None, headers=None):
                            data = urlencode(form).encode() if form is not None else None
                            request = Request(base + path, data=data, headers=headers or {})
                            try:
                                return opener.open(request, timeout=4)
                            except HTTPError as error:
                                return error
                        with fetch("/setup", {"start": initial, "new": "fixture-password", "repeat": "fixture-password", "csrf": auth.setup_csrf}, {"X-Forwarded-Proto": "https" if mode == "http" else "http"}) as reply:
                            self.assertEqual(reply.status, 200)  # redirect followed
                        c = next(iter(jar))
                        self.assertEqual(c.name, HTTP_LOCAL_COOKIE if mode == "http" else LOCAL_COOKIE)
                        self.assertEqual(c.secure, mode == "https")
                        with fetch("/operator/mcp-settings") as reply:
                            self.assertEqual(reply.status, 200)
                            self.assertIn(b'/manifest.webmanifest', reply.read())
                        with fetch("/logout", {"csrf": auth.csrf}) as reply:
                            self.assertEqual(reply.status, 200)
                        self.assertFalse(list(jar))
                        with fetch("/login", {"csrf": auth.setup_csrf, "username": "operator", "password": "fixture-password", "remember": "1"}) as reply:
                            self.assertEqual(reply.status, 200)
                        c = next(iter(jar))
                        self.assertIsNotNone(c.expires)
                        self.assertEqual(c.secure, mode == "https")
                        with fetch("/operator/session-status") as reply:
                            self.assertEqual(reply.status, 204)
                    finally:
                        server.shutdown()
                        thread.join(3)
                        server.server_close()
