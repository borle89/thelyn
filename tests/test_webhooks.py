import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from homelab_commander.webhooks import CONFIG, Receiver, WebhookError, load_settings


class WebhookTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "routes.json"
        self.box = self.root / "inbox.sqlite"
        self.credentials = self.root / "credentials.json"
        self.tokenfile = self.root / "synthetic-token"
        self.token = "fixture-secret-only"
        self.private(self.tokenfile, self.token)
        self.private(self.credentials, json.dumps({"credentials": {"receiver-key": str(self.tokenfile)}}))
        self.raw = {"inbox": str(self.box), "routes": {
            "bearer": {"auth": {"kind": "bearer", "credential_ref": "receiver-key"}, "max_body": 64},
            "gitea": {"auth": {"kind": "hmac-sha256", "credential_ref": "receiver-key",
                               "signature_header": "X-Gitea-Signature"},
                      "delivery_header": "X-Gitea-Delivery"},
            "internal": {},
        }}
        self.private(self.config, json.dumps(self.raw))
        self.env = {CONFIG: str(self.config), "HOMELAB_COMMANDER_CREDENTIALS_CONFIG": str(self.credentials)}
        context = patch.dict(os.environ, self.env)
        context.start()
        self.addCleanup(context.stop)
        self.start()

    @staticmethod
    def private(path, content):
        path.write_text(content)
        path.chmod(0o600)

    def start(self):
        self.receiver = Receiver(("127.0.0.1", 0), load_settings())
        self.thread = threading.Thread(target=self.receiver.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.stop)
        self.address = self.receiver.server_address

    def stop(self):
        if self.receiver is not None:
            self.receiver.shutdown()
            self.receiver.server_close()
            self.thread.join(timeout=3)
            self.receiver = None

    def post(self, path, body=b"", **headers):
        conn = HTTPConnection(*self.address, timeout=3)
        try:
            conn.request("POST", path, body, headers=headers)
            result = conn.getresponse()
            return result.status, json.loads(result.read())
        finally:
            conn.close()

    def api(self, *calls, include_gitea=False, configured=True):
        init = {"id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "fixture", "version": "1"}}}
        frames = [init, {"method": "notifications/initialized"}]
        for number, (tool, args) in enumerate(calls, 2):
            frames.append({"id": number, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
               "PYTHONDONTWRITEBYTECODE": "1"}
        if not configured:
            env.pop(CONFIG, None)
        if include_gitea:
            env.update(HOMELAB_COMMANDER_GITEA_URL="https://unused.invalid",
                       HOMELAB_COMMANDER_GITEA_CREDENTIAL_REF="receiver-key")
        response = subprocess.run([sys.executable, "-B", "-m", "homelab_commander.server"],
                                  input="".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in frames),
                                  text=True, capture_output=True, timeout=6, env=env, check=True)
        return [json.loads(line)["result"] for line in response.stdout.splitlines()][1:]

    @staticmethod
    def request(resource, **parameters):
        return {"operation": f"webhook-in.{resource}", "parameters": parameters}

    def test_scoped_durable_idempotent_inbox_no_body_or_auth_in_mcp(self):
        body = b'{"action":"do not execute","text":"malicious fixture"}'
        delivery = {"X-Commander-Delivery": "receipt-A"}
        auth = {"Authorization": "Bearer " + self.token}
        first_status, first = self.post("/webhooks/bearer", body, **delivery, **auth)
        self.assertEqual(first_status, 202)
        ident = first["receipt"]["id"]
        self.assertEqual(first["receipt"]["seq"], 1)
        self.assertFalse(first["duplicate"])
        self.assertEqual(self.box.stat().st_mode & 0o777, 0o600)
        # Another route can reuse the same delivery ID but cannot access this receipt.
        self.assertEqual(self.post("/webhooks/internal", b"unrelated", **delivery)[1]["receipt"]["seq"], 1)
        self.stop()
        self.start()
        status, duplicate = self.post("/webhooks/bearer", body, **delivery, **auth)
        self.assertEqual((status, duplicate["receipt"]["id"], duplicate["duplicate"]), (200, ident, True))
        self.assertEqual(self.post("/webhooks/bearer", b"different", **delivery, **auth)[0], 409)
        result = self.api(
            ("operation_discover", {}),
            ("operation_query", self.request("list_events", route="bearer")),
            ("operation_query", self.request("get_event", route="internal", event_id=ident)),
            ("operation_query", self.request("get_event", route="bearer", event_id=ident)),
            ("operation_execute", self.request("get_event", route="bearer", event_id=ident)),
            include_gitea=True,
        )
        self.assertNotIn(self.token, json.dumps(result))
        self.assertNotIn("malicious fixture", json.dumps(result))
        parse = lambda i: json.loads(result[i]["content"][0]["text"])
        operations = parse(0)["operations"]
        self.assertTrue(any(item["module"] == "gitea" for item in operations))
        self.assertEqual({item["id"]: item["tool"] for item in operations if item["module"] == "webhook-in"},
                         {"webhook-in.list_events": "operation_query", "webhook-in.get_event": "operation_query"})
        self.assertEqual(parse(1)["events"], [first["receipt"]])
        self.assertIsNone(parse(2)["receipt"])
        self.assertEqual(parse(3)["receipt"], first["receipt"])
        self.assertTrue(result[4]["isError"])
        with sqlite3.connect(self.box) as db:
            self.assertEqual(db.execute("SELECT body FROM events WHERE id=?", (ident,)).fetchone(), (body,))

    def test_hmac_exact_payload_and_bearer_only_when_configured(self):
        body = b'{"action":"completed"}'
        signature = hmac.new(self.token.encode(), body, "sha256").hexdigest()
        self.assertEqual(self.post("/webhooks/gitea", body, **{"X-Gitea-Signature": signature})[0], 202)
        self.assertEqual(self.post("/webhooks/gitea", body + b" ", **{"X-Gitea-Signature": signature})[0], 401)
        self.assertEqual(self.post("/webhooks/bearer", body)[0], 401)
        self.assertEqual(self.post("/webhooks/bearer", body, Authorization="Bearer other")[0], 401)
        self.assertEqual(self.post("/webhooks/internal", body)[0], 202)
        self.assertEqual(self.post("/webhooks/internal?token=" + self.token, body)[0], 404)

    def test_size_validation_missing_route_and_rotation(self):
        auth = {"Authorization": "Bearer " + self.token}
        self.assertEqual(self.post("/webhooks/bearer", b"x" * 65, **auth)[0], 413)
        self.assertEqual(self.post("/webhooks/unknown", b"secret")[0], 404)
        self.assertEqual(self.post("/webhooks/bearer", b"sample", **{
            **auth, "X-Commander-Delivery": "invalid delivery"})[0], 400)
        self.private(self.tokenfile, "fixture-rotated")
        self.assertEqual(self.post("/webhooks/bearer", b"old", **auth)[0], 401)
        self.assertEqual(self.post("/webhooks/bearer", b"new", Authorization="Bearer fixture-rotated")[0], 202)
        self.tokenfile.unlink()
        self.assertEqual(self.post("/webhooks/bearer", b"new", Authorization="Bearer fixture-rotated")[0], 503)

    def test_cursor_and_unconfigured_provider(self):
        for _ in range(3):
            self.assertEqual(self.post("/webhooks/internal", b"ignored")[0], 202)
        first, second = self.api(("operation_query", self.request("list_events", route="internal", limit=2)),
                                 ("operation_query", self.request("list_events", route="internal", after=2, limit=2)))
        page = lambda entry: json.loads(entry["content"][0]["text"])
        self.assertEqual([x["seq"] for x in page(first)["events"]], [1, 2])
        self.assertEqual(page(first)["next_after"], 2)
        self.assertEqual([x["seq"] for x in page(second)["events"]], [3])
        self.assertIsNone(page(second)["next_after"])
        discovery, unavailable = self.api(
            ("operation_discover", {"module": "webhook-in"}),
            ("operation_query", self.request("list_events", route="internal")),
            configured=False,
        )
        self.assertFalse(discovery.get("isError"), discovery)
        self.assertEqual(page(discovery)["operations"], [])
        self.assertTrue(unavailable["isError"])

    def test_reject_ambiguous_length_and_never_ack_failed_storage(self):
        conn = HTTPConnection(*self.address, timeout=3)
        try:
            conn.putrequest("POST", "/webhooks/internal")
            conn.putheader("Content-Length", "0")
            conn.putheader("Content-Length", "2")
            conn.endheaders()
            result = conn.getresponse()
            self.assertEqual(result.status, 400)
            result.read()
        finally:
            conn.close()
        with patch.object(self.receiver.inbox, "append", side_effect=sqlite3.OperationalError("sensitive fixture")):
            code, response = self.post("/webhooks/internal", b"event")
            self.assertEqual((code, response), (503, {"error": "inbox-unavailable"}))
        with sqlite3.connect(self.box) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_reject_unsafe_configuration_without_values_in_errors(self):
        self.raw["routes"]["gitea"]["auth"]["credential_ref"] = "fixture value must stay private"
        self.private(self.config, json.dumps(self.raw))
        with self.assertRaisesRegex(WebhookError, "^Invalid webhook configuration$"):
            load_settings()
