from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from homelab_commander import platform_events, platform_webhooks, webhook_triage


class TriageWebhookAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "outbox.sqlite"
        self.now = 1800000000
        self.calls = []
        calls = self.calls

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.headers.get("X-Thelyn-Event-ID"), payload))
                self.send_response(202)
                self.end_headers()

        http = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        worker = Thread(target=http.serve_forever)
        worker.start()
        self.addCleanup(http.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(http.shutdown)
        self.config = {"diagnosis":{"url":f"http://127.0.0.1:{http.server_port}/webhook",
                                    "events":["triage.completed"]}}
        self.box = self.outbox()
        self.rows = []
        self.reads = []

    def outbox(self):
        return platform_webhooks.WebhookOutbox(self.path, config=lambda:self.config, clock=lambda:self.now)

    def report(self, when, status, **extra):
        return {"result_id":str(uuid4()), "completed_at":datetime.fromtimestamp(when, timezone.utc).isoformat(),
                "target":"fixture", "service":"http_service", "result_status":status,
                "actor":"private-actor", "checks":"private-evidence"} | extra

    def read(self, request):
        self.reads.append(request["operation"])
        self.assertEqual(request["operation"], "diagnosis.history")
        offset, limit = (request["parameters"][k] for k in ("offset","limit"))
        return {"results":self.rows[offset:offset+limit],
                "next_offset":offset+limit if len(self.rows)>offset+limit else None}

    def test_activation_catchup_restart_delivery_and_truthful_outcomes(self):
        self.rows = [self.report(self.now-1, "healthy")]
        webhook_triage.collect(self.box, self.read)
        self.assertFalse(self.box.deliver_one())
        self.now += 3
        self.rows[0:0] = [self.report(self.now, "failing"), self.report(self.now-1, "incomplete"),
                         self.report(self.now-2, "healthy", action_required=False)]
        self.box = self.outbox()  # worker restarted after completed reports
        webhook_triage.collect(self.box, self.read)
        webhook_triage.collect(self.box, self.read)
        while self.box.deliver_one():
            pass
        self.assertEqual(len(self.calls), 3)
        sent = {event["data"]["diagnosis_ref"]:(identity,event) for identity,event in self.calls}
        for row, expected in zip(self.rows[:3], ("issue_detected","incomplete","healthy")):
            identity, event = sent[row["result_id"]]
            self.assertEqual(identity, event["event_id"])
            self.assertEqual(event["data"]["outcome"], expected)
            self.assertEqual(event["data"]["ui_path"], "/operator/triage?result_id="+row["result_id"])
            self.assertNotIn("private-actor", json.dumps(event))
            self.assertNotIn("private-evidence", json.dumps(event))
        self.assertNotIn("action_required", sent[self.rows[0]["result_id"]][1]["data"])
        self.assertNotIn("action_required", sent[self.rows[1]["result_id"]][1]["data"])
        self.assertIs(sent[self.rows[2]["result_id"]][1]["data"]["action_required"], False)
        self.now += 7*86400+1
        self.box.prune()
        self.box = self.outbox()
        webhook_triage.collect(self.box, self.read)
        self.assertFalse(self.box.deliver_one())
        self.assertEqual(len(self.calls), 3)

    def test_unknown_action_optional_and_custom_payload(self):
        report = self.report(self.now, "incomplete")
        _, _, data = webhook_triage.summary_event(report)
        event = platform_events.make_event("triage.completed", data, self.now)
        payload = platform_webhooks.render_payload({"action":{"$field":"data.action_required"}}, event)
        self.assertEqual(payload, {"action":None})
        event = platform_events.make_event("triage.completed", data | {"action_required":True}, self.now)
        self.assertIs(event["data"]["action_required"], True)
