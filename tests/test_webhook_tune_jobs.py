import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from homelab_commander.platform_webhooks import WebhookOutbox
from homelab_commander.webhook_tune_jobs import PackageWebhookJobs


class Gateway:
    def __init__(self, path):
        self.registry = SimpleNamespace(db=sqlite3.connect(path))
        self.sessions = {"lab":object()}
        self.results = {}
        self.calls = []
    async def request(self, agent, request, *, expected):
        assert self.sessions[agent] is expected
        self.calls.append(request)
        return self.results[request["job_id"]]


class PackageOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_apply_job_outcomes_recovered_after_restart_and_sent_over_http(self):
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1",0),Receiver) as srv:
            root=Path(work)
            gateway=Gateway(root/"registry")
            outbox=WebhookOutbox(root/"outbox",config=lambda:{"test":{
                "url":f"http://127.0.0.1:{srv.server_port}/",
                "events":["update.tune.succeeded","update.tune.failed"]}})
            jobs=PackageWebhookJobs(gateway,outbox)
            ids=[digit*32 for digit in "abcd"]
            for job in ids:
                request={"operation":"package_job","job_id":job,"action":"apply","all":False,"packages":["shell"]}
                jobs.accepted("lab",request,{"status":"accepted","job_id":job})
                jobs.accepted("lab",request,{"status":"accepted","job_id":job})
            # Refresh is not an update and must not be tracked.
            jobs.accepted("lab",{"operation":"package_job","job_id":"e"*32,"action":"refresh"},
                          {"status":"accepted","job_id":"e"*32})
            gateway.registry.db.close()
            gateway=Gateway(root/"registry")
            jobs=PackageWebhookJobs(gateway,outbox)
            def result(job,status,rows):
                return {"job_id":job,"action":"apply","manager":"apt","status":status,"changes":rows}
            def change(name,state,after):
                return {"name":name,"before":"1","candidate":"2","after":after,"status":state}
            gateway.results={
                ids[0]:result(ids[0],"applied",[change("shell","applied","2")]),
                ids[1]:result(ids[1],"partial",[change("curl","applied","2"),change("openssl","not_applied","1")]),
                ids[2]:result(ids[2],"unconfirmed",[change("shell","changed_unconfirmed","3")]),
                ids[3]:result(ids[3],"failed",[change("shell","not_applied","1")])}
            thread=threading.Thread(target=srv.serve_forever,daemon=True)
            thread.start()
            try:
                await jobs.tick()
                self.assertEqual(len(gateway.calls),4)
                while outbox.deliver_one():
                    pass
                self.assertEqual(len(received),4)
                self.assertEqual({(e["event_type"],e["data"]["component"]) for e in received},
                    {("update.tune.succeeded","apt:shell"),("update.tune.succeeded","apt:curl"),
                     ("update.tune.failed","apt:openssl"),("update.tune.failed","apt:shell")})
                self.assertTrue(all(e["data"]["target"]=="agent.lab" for e in received))
                self.assertTrue(all(e["data"]["rollback"]=="not_supported" for e in received if e["event_type"].endswith("failed")))
                await jobs.tick()
                jobs.observe("lab",gateway.results[ids[0]])
                self.assertEqual(len(gateway.calls),4)
                self.assertFalse(outbox.deliver_one())
            finally:
                gateway.registry.db.close()
                srv.shutdown()
                thread.join(timeout=3)

class PackagePagedOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_pages_are_collected_before_completion(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as work:
            job = "a" * 32
            class PagedGateway(Gateway):
                async def request(self, agent, request, *, expected):
                    self.calls.append(request)
                    offset = request.get("offset", 0)
                    changes = [{"name": f"pkg{i}", "before": "1", "candidate": "2", "after": "2", "status": "applied"} for i in range(offset, min(offset + 50, 125))]
                    return {"job_id": job, "action": "apply", "manager": "apt", "status": "applied", "changes": changes,
                            "truncated": offset < 100, "next_offset": offset + 50 if offset < 100 else None}
            gateway = PagedGateway(Path(work) / "paged")
            outbox = Mock()
            jobs = PackageWebhookJobs(gateway, outbox)
            jobs.accepted("lab", {"operation": "package_job", "action": "apply", "job_id": job}, {"status": "accepted", "job_id": job})
            await jobs.tick()
            self.assertEqual(outbox.publish.call_count, 125)
            self.assertEqual([x.get("offset", 0) for x in gateway.calls], [0, 50, 100])
            self.assertEqual(gateway.registry.db.execute("SELECT completed FROM outgoing_tune_package_job").fetchone()[0], 1)
            gateway.registry.db.close()
