from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
import unittest
from unittest.mock import patch

from homelab_commander import monitoring_events, webhooks
from homelab_commander.web_incoming_webhooks import PATH, IncomingWebhookEditor, render, receiver_address
from homelab_commander.web_ui import OperatorAuth, make_server


class IncomingWebUI(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        token = d / "auth"
        token.write_text("test-key")
        self.config = d / "routes.json"
        self.inbox = d / "inbox.sqlite"
        self.config.write_text(json.dumps({"inbox": str(self.inbox), "routes": {}}))
        self.config.chmod(0o600)
        self.env = {webhooks.CONFIG: str(self.config)}
        self.editor = IncomingWebhookEditor(self.env)
        operator = OperatorAuth(token)
        self.csrf = operator.csrf
        ui = make_server("127.0.0.1", 0, {"operations": []},
                         operator=operator, incoming_webhooks=self.editor)
        self.port = ui.server_port
        self.start(ui)
        receiver = webhooks.Receiver(("127.0.0.1", 0),
            webhooks.load_settings(self.env, allow_empty=True),
            resolve=lambda ref: "sender-secret" if ref == "fixture-ref" else "other-secret",
            reload_settings=lambda: webhooks.load_settings(self.env, allow_empty=True))
        self.receiver_port = receiver.server_port
        self.start(receiver)

    def start(self, server):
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
                "revision": self.editor.revision(self.editor.config())}
        return self.call("POST", data=form | fields)

    def send(self, body, token="sender-secret", route="fixture"):
        conn = HTTPConnection("127.0.0.1", self.receiver_port, timeout=3)
        try:
            conn.request("POST", "/webhooks/" + route, body=json.dumps(body),
                         headers={"Authorization":"Bearer " + token, "Content-Type":"application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def settings(self):
        return {"template":"generic", "auth":"bearer", "credential_ref":"fixture-ref",
                "delivery_header":"X-Commander-Delivery", "signature_header":"X-Commander-Signature",
                "max_body":"65536",
                "mapping":json.dumps({"fields":{"check_id":"id","state":"status"},
                                      "states":{"bad":"down","ok":"up"}})}

    def test_create_receive_project_delete_without_restart(self):
        self.assertEqual(self.call(auth=False)[0], 401)
        self.assertIn(PATH, self.call("GET", "/webhooks")[1])
        self.assertEqual(self.send({})[0], 404)
        settings = self.settings()
        self.assertEqual(self.post("create", "fixture", **settings)[0], 303)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        status, page = self.call()
        self.assertEqual(status, 200)
        for label in ("kuma", "grafana", "alertmanager", "zabbix", "github", "gitea", "backup", "diun", "generic"):
            self.assertIn(label, page)
        self.assertIn("POST /webhooks/fixture", page)
        addressed = render(self.editor,self.csrf,lambda en,de:en,
                           addresses=("https://192.0.2.10:18449/mcp","https://mcp.example.invalid/mcp"),
                           copy_script="/operator/ai-clients/copy.js")
        self.assertIn("https://192.0.2.10:18449/webhooks/fixture",addressed)
        self.assertIn("https://mcp.example.invalid/webhooks/fixture",addressed)
        self.assertIn('data-copy-input="webhook-local-fixture"',addressed)
        self.assertIn("reachability not verified",addressed)
        self.assertEqual(receiver_address("https://private:secret@example.invalid/mcp","fixture"),"")
        self.assertEqual(receiver_address("https://example.invalid/mcp?token=secret","fixture"),"")

        self.assertIn("/operator/history?route=fixture", page)
        self.assertNotIn("fixture-ref", page)
        self.assertNotIn("sender-secret", page)
        self.assertEqual(self.send({"id":"api", "status":"bad"}, token="wrong")[0], 401)
        self.assertEqual(self.send({"id":"api", "status":"bad", "secret":"never-for-history"})[0], 202)
        with patch.dict(os.environ, self.env):
            data = monitoring_events.events("fixture")
        self.assertEqual(data["events"][0]["state"], "down")
        self.assertNotIn("never-for-history", json.dumps(data))
        self.assertEqual(self.post("save", "fixture", **(settings | {"credential_ref":""}))[0], 303)
        self.assertEqual(self.send({"id":"api", "status":"ok"})[0], 202)
        self.assertEqual(self.post("delete", "fixture")[0], 303)
        self.assertEqual(self.send({"id":"api", "status":"ok"})[0], 404)
        with webhooks.Inbox(self.inbox)._connect(read_only=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_invalid_and_stale_edits_do_not_change_live_routes(self):
        settings = self.settings()
        self.assertEqual(self.post("create", "fixture", **settings)[0], 303)
        self.assertEqual(self.post("save", "fixture", **(settings | {"csrf":"bad"}))[0], 403)
        self.assertEqual(self.post("save", "fixture", **(settings | {"revision":"stale"}))[0], 409)
        self.assertEqual(self.post("save", "fixture", **(settings | {"template":"kuma"}))[0], 400)
        self.assertEqual(self.post("save", "fixture", **(settings | {"mapping":'{"fields":{"state":"x[0]"},"states":{"x":"up"}}'}))[0], 400)
        self.assertEqual(self.send({"id":"api","status":"bad"})[0], 202)
        self.assertEqual(self.editor.config()["routes"]["fixture"]["monitoring"]["source_format"], "generic")
