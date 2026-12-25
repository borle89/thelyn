from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
import unittest

from homelab_commander import platform_webhooks, webhook_out
from homelab_commander.web_outgoing_webhooks import PATH, OutgoingWebhookEditor
from homelab_commander.web_ui import OperatorAuth, make_server


class OutgoingWebUI(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        token = d / "auth"
        token.write_text("test-key")
        self.config = d / "config.json"
        self.config.write_text('{"destinations":{}}')
        self.config.chmod(0o600)
        self.env = {webhook_out.ENV: str(self.config),
                    platform_webhooks.STATE_ENV: str(d / "queue")}
        self.editor = OutgoingWebhookEditor(self.env)
        operator = OperatorAuth(token)
        self.csrf = operator.csrf
        server = make_server("127.0.0.1", 0, {"operations": []},
                             operator=operator, outgoing_webhooks=self.editor)
        self.port = server.server_port
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(server.shutdown)

    def call(self, method="GET", path=PATH, data=None, auth=True):
        headers = {"Authorization": "Bearer test-key"} if auth else {}
        body = None
        if data is not None:
            body = urlencode(data, doseq=True)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def post(self, action, name, **fields):
        form = {"csrf": self.csrf, "action": action, "name": name,
                "revision": self.editor.revision(self.editor.targets())}
        return self.call("POST", data=form | fields)

    def test_operator_configuration_test_and_history(self):
        self.assertEqual(self.call(auth=False)[0], 401)
        self.assertEqual(self.call("GET", "/webhooks")[0], 200)
        self.assertIn(PATH, self.call("GET", "/webhooks")[1])
        self.assertIn("agent.paired", self.call()[1])
        data = {"url":"http://127.0.0.1:9/hidden-url", "headers":'{"X-Key":"hidden-key"}',
                "payload":'{"event":{"$field":"event_type"},"literal":"hidden-payload"}',
                "enabled":"1", "events":["agent.paired", "agent.reachable"]}
        self.assertEqual(self.post("create", "notifications", **data)[0], 303)
        self.assertEqual(self.post("create", "secondary", url="https://example.invalid",
                                   headers="", payload="", events=["agent.paired"])[0], 303)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.editor.targets()["notifications"]["events"], data["events"])
        status, page = self.call()
        self.assertEqual(status, 200)
        self.assertIn("notifications", page)
        self.assertIn("secondary", page)
        self.assertIn("X-Key", page)
        self.assertIn("http://127.0.0.1:9/…", page)
        self.assertIn("https://example.invalid", page)
        for secret in ("hidden-url", "hidden-key", "hidden-payload"):
            self.assertNotIn(secret, page)
        self.assertEqual(self.post("save", "notifications", url="", headers="", payload="",
                                   enabled="1", events=["agent.paired"])[0], 303)
        self.assertEqual(self.editor.targets()["notifications"]["headers"]["X-Key"], "hidden-key")
        self.assertEqual(self.post("test", "notifications")[0], 303)
        self.assertIn("Pending", self.call()[1])
        # Synthetic receiver response; no real network send.
        store = platform_webhooks.WebhookOutbox(self.env[platform_webhooks.STATE_ENV],
            config=self.editor.targets,
            sender=lambda *args, **kwargs: {"state":"delivered","http_status":202,"error":None})
        self.assertTrue(store.deliver_one())
        page = self.call()[1]
        self.assertIn("Delivered", page)
        self.assertIn("202", page)
        self.assertIn("data-local-time", page)
        self.assertIn("webhook.test", page)
        self.assertNotIn("hidden-key", page)
        self.assertEqual(self.post("delete", "notifications")[0], 303)
        self.assertNotIn("notifications", self.editor.targets())
        self.assertIn("webhook.test", self.call()[1])

    def test_conflict_invalid_values_and_no_implicit_test(self):
        fields = {"url":"https://example.invalid", "headers":"{}", "payload":"", "events":["agent.paired"]}
        self.assertEqual(self.post("create", "foo", **fields)[0], 303)
        self.assertEqual(self.post("save", "foo", **(fields | {"revision":"stale"}))[0], 409)
        self.assertEqual(self.post("save", "foo", **(fields | {"csrf":"bad"}))[0], 403)
        self.assertEqual(self.post("save", "foo", **(fields | {"events":["unknown"]}))[0], 400)
        self.assertEqual(self.post("save", "foo", **(fields | {"payload":'{"bad":{"$field":"missing"}}'}))[0], 400)
        self.assertEqual(self.editor.store().history(), [])
        self.assertIsNone(self.editor.store().status("foo")["last_delivery"])
