"""Real native HTTP existing-operator boundary and actual browser JS fixture."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest

from homelab_commander.web_ui import make_server
from homelab_commander import web_push_ui


class PushUI(unittest.TestCase):
    def test_https_guide_uses_the_configured_listener(self):
        for language in (0, 1):
            help_text = web_push_ui.https_help(lambda en, de: (en, de)[language])
            self.assertIn("COMMANDER_WEB_UI_PUBLISH_IP", help_text)
            self.assertIn("COMMANDER_WEB_UI_PUBLISH_PORT", help_text)
            self.assertIn("reverse_proxy 127.0.0.1:18544", help_text)
            self.assertNotIn("Keep the existing Web UI bound to 127.0.0.1", help_text)
            self.assertNotIn("Belasse die Weboberfläche auf 127.0.0.1", help_text)

    def test_existing_auth_csrf_no_subscription_on_get(self):
        class ExistingOperator:
            csrf = "fixture-csrf"
            def valid(self, values):
                return values == ["Bearer existing-login"]
        class FakePush:
            public_key = "public-fixture-key"
            events = []
            def subscribe(self, subscription, language):
                self.events.append(("subscribe", subscription, language))
                return {"subscribed": True}
            def unsubscribe(self, endpoint):
                self.events.append(("unsubscribe", endpoint))
                return {"subscribed": False}
        service = FakePush()
        with make_server("127.0.0.1", 0, {"operations": []}, operator=ExistingOperator(),
                         push_service=service) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                def call(path, *, method="GET", data=None, signed=True):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                        headers = {"Authorization": "Bearer existing-login"} if signed else {}
                        body = json.dumps(data).encode() if data is not None else None
                        if body:
                            headers["Content-Type"] = "application/json"
                        conn.request(method, path, body=body, headers=headers)
                        result = conn.getresponse()
                        return result.status, dict(result.getheaders()), result.read()
                path = "/operator/web-push"
                self.assertEqual(call(path, signed=False)[0], 401)
                self.assertEqual(call(path, method="POST", data={"csrf": "fixture-csrf"}, signed=False)[0], 401)
                status, headers, body = call(path)
                self.assertEqual(status, 200)
                self.assertIn(b"public-fixture-key", body)
                self.assertIn(b"fixture-csrf", body)
                self.assertIn(b'id="push-enable"', body)
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(service.events, [])
                self.assertIn(b"/operator/web-push", call("/operator/settings")[2])
                payload = {"action": "subscribe", "subscription": {"example": "not-logged"}, "language": "en"}
                self.assertEqual(call(path, method="POST", data={**payload, "csrf": "wrong"})[0], 403)
                self.assertEqual(service.events, [])
                status, _, body = call(path, method="POST", data={**payload, "csrf": "fixture-csrf"})
                self.assertEqual((status, json.loads(body)), (200, {"subscribed": True}))
                self.assertEqual(service.events, [("subscribe", {"example": "not-logged"}, "en")])
                status, _, body = call(path, method="POST", data={"csrf": "fixture-csrf", "action": "unsubscribe",
                                                                   "endpoint": "https://push.invalid/test"})
                self.assertEqual((status, json.loads(body)), (200, {"subscribed": False}))
                self.assertEqual(call(path, method="POST", data={"csrf": "fixture-csrf", "action": "send"})[0], 400)
            finally:
                server.shutdown()
                thread.join(3)

    @unittest.skipUnless(shutil.which("node"), "Node.js not installed")
    def test_permission_is_only_requested_by_explicit_click(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "push.js"
            script.write_bytes(web_push_ui.SCRIPT)
            fixture = Path(__file__).with_name("web_push_fixture.js")
            subprocess.run(["node", str(fixture), str(script)], check=True, timeout=10)
