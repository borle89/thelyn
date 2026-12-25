from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from homelab_commander import platform_events, platform_webhooks, webhook_approvals, webhook_out


class ApprovalWebhookTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/"approvals.sqlite3"
        self.path=self.root/"outbox.sqlite"
        self.config=self.root/"config.json"
        self.calls=[]
        calls=self.calls
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def do_POST(self):
                calls.append((self.headers.get("X-Thelyn-Event-ID"),
                              json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(202)
                self.end_headers()
        http=ThreadingHTTPServer(("127.0.0.1",0),Receiver)
        thread=Thread(target=http.serve_forever)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join,3)
        self.addCleanup(http.shutdown)
        self.config.write_text(json.dumps({"destinations":{"fixture":{
            "url":f"http://127.0.0.1:{http.server_port}/notify",
            "events":["approval.requested","approval.granted","approval.denied","approval.expired"]}}}))
        self.config.chmod(0o600)
        # Exact redacted projection contract. Deliberately no original request
        # table: the consumer cannot read, decide, expire or replay a request.
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("""CREATE TABLE semantic_transitions(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                kind TEXT NOT NULL, occurred INTEGER NOT NULL, expires INTEGER NOT NULL,
                action TEXT, UNIQUE(request_id,kind))""")
        self.env={webhook_out.ENV:str(self.config),platform_webhooks.STATE_ENV:str(self.path),
                  webhook_approvals.ENV:str(self.source)}

    def transition(self,request,kind,now=1800000000,action="proxmox.guest_power"):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO semantic_transitions(request_id,kind,occurred,expires,action) VALUES(?,?,?,?,?)",
                       (request,kind,now,now+300,action))

    def test_worker_actual_delivery_and_no_old_replay(self):
        oldest="a"*32
        self.transition(oldest,"requested")
        with patch.dict(os.environ,self.env,clear=True):
            self.assertEqual(platform_webhooks.main(["--once"]),0)
            self.assertEqual(self.calls,[])
            first,second,third=("b"*32,"c"*32,"d"*32)
            for request,kind in ((first,"requested"),(first,"granted"),
                                 (second,"requested"),(second,"denied"),
                                 (third,"requested"),(third,"expired")):
                self.transition(request,kind)
            self.assertEqual(platform_webhooks.main(["--once"]),0)
            self.assertEqual(platform_webhooks.main(["--once"]),0)
        self.assertEqual(len(self.calls),6)
        sent={(evt["data"]["request_id"],evt["event_type"]):evt for _,evt in self.calls}
        self.assertEqual(set(sent),{(first,"approval.requested"),(first,"approval.granted"),
            (second,"approval.requested"),(second,"approval.denied"),
            (third,"approval.requested"),(third,"approval.expired")})
        for identity,event in self.calls:
            self.assertEqual(identity,event["event_id"])
            self.assertEqual(set(event["data"]) - {"ui_path"},{"request_id","expires_at","action"})
            self.assertEqual(event["data"]["action"],"proxmox.guest_power")
        self.assertIn("/operator/approvals#approval-"+first,sent[first,"approval.requested"]["data"]["ui_path"])
        self.assertNotIn("ui_path",sent[first,"approval.granted"]["data"])
        self.assertEqual(len({identity for identity,_ in self.calls}),6)

    def test_missing_source_unavailable_without_mutation_and_pause_separate(self):
        missing=self.root/"not-there.sqlite"
        with patch.dict(os.environ,self.env | {webhook_approvals.ENV:str(missing)},clear=True):
            self.assertEqual(platform_webhooks.main(["--once"]),1)
        self.assertFalse(missing.exists())
        self.assertEqual(self.calls,[])
        specs={x["event_type"]:x for x in platform_events.catalogue()["events"]}
        for kind in ("requested","granted","denied","expired"):
            self.assertEqual(specs["approval."+kind]["source"],"approval-worker")
        for kind in ("pause_started","pause_ended"):
            self.assertEqual(specs["approval."+kind]["source"],"policy-pause-worker")
