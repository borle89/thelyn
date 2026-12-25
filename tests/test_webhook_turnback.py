"""Independent Turnback sources and real notification sink, no running Commander."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlencode
from unittest.mock import patch

from homelab_commander.platform_webhooks import WebhookOutbox
from homelab_commander.webhook_turnback import collect
from homelab_commander.turnback_scheduler import Scheduler
from homelab_commander.web_turnback import Turnback
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"recovery"))
import backup_delivery
import encrypted_recovery
from test_backup_delivery import LocalTransport
from watchdog import tick
from turnback_events import record
from recovery_web import RecoveryServer


class TurnbackEventsTests(unittest.TestCase):
    def test_backup_outage_and_staged_recovery_delivered_from_independent_receipts(self):
        received=[]
        class Sink(BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1",0),Sink) as sink:
            root=Path(work)
            state,source,receiver,receipts,output=(root/name for name in ("state","source","receiver","receipts","output"))
            for folder in (state,source,receiver,receipts,output):
                folder.mkdir()
            (receiver/"generations").mkdir()
            encrypted_recovery.init_keypair(receiver/"keys","fixture password")
            (source/"config").write_text("fixture private content")
            transport=LocalTransport()
            worker=Scheduler(state,source,[],backup_delivery,targets=lambda:["fixture"],transport=lambda *_:transport)
            worker.tick("2026-01-01")
            Turnback(state).register("fixture",str(receiver),str(Path(backup_delivery.__file__)),"https://fixture.invalid/recovery/")
            wd=root/"watchdog.json"
            with patch.dict(os.environ,{"HOMELAB_COMMANDER_TURNBACK_WEBHOOK_RECEIPTS":str(receipts),
                                        "HOMELAB_COMMANDER_TURNBACK_WATCHDOG_STATE":str(wd)}):
                worker.tick("2026-01-01")
                transport.lose_receipt=True
                worker.tick("2026-01-02")
                self.assertEqual(Turnback(state).read()["status"],"backup_failed")
                worker.tick("2026-01-02")
                self.assertEqual(Turnback(state).read()["status"],"backup_confirmed")
                for _ in range(4):
                    tick(wd,lambda:False,lambda:True,emit=record)
                incident=json.loads(wd.read_text())["incident_id"]
                generation=sorted((receiver/"generations").glob("*.cms"))[-1].name
                with RecoveryServer(("127.0.0.1",0),receiver/"generations",receiver/"keys",output) as recovery:
                    server_thread=threading.Thread(target=recovery.serve_forever,daemon=True)
                    server_thread.start()
                    def restore(passphrase):
                        c=HTTPConnection("127.0.0.1",recovery.server_port,timeout=10)
                        try:
                            c.request("POST","/recover",urlencode({"token":recovery.form_token,"generation":generation,
                                "passphrase":passphrase,"action":"restore"}),{"Content-Type":"application/x-www-form-urlencoded"})
                            r=c.getresponse()
                            r.read()
                            return r.status
                        finally:
                            c.close()
                    try:
                        self.assertEqual(restore("wrong"),422)
                        self.assertEqual(restore("fixture password"),200)
                    finally:
                        recovery.shutdown()
                        server_thread.join(3)
            thread=threading.Thread(target=sink.serve_forever,daemon=True)
            thread.start()
            try:
                kinds=["turnback.backup_succeeded","turnback.backup_failed","turnback.recovery_activated",
                       "turnback.recovery_succeeded","turnback.recovery_failed"]
                box=WebhookOutbox(root/"independent-outbox.db",config=lambda:{"test":{
                    "url":f"http://127.0.0.1:{sink.server_port}/","events":kinds}})
                collect(box,receipts)
                while box.deliver_one():
                    pass
                collect(box,receipts)
                self.assertFalse(box.deliver_one())
                self.assertEqual(set(e["event_type"] for e in received),set(kinds))
                self.assertEqual(sum(e["event_type"]=="turnback.recovery_activated" for e in received),1)
                self.assertTrue(all(e["data"]["incident_id"]==incident for e in received if e["event_type"].startswith("turnback.recovery")))
                self.assertNotIn("fixture password",json.dumps(received))
                self.assertNotIn("fixture private content",json.dumps(received))
                self.assertNotIn("fixture.invalid",json.dumps(received))
            finally:
                sink.shutdown()
                thread.join(3)
