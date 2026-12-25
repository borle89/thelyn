import json
from pathlib import Path
import tempfile
import threading
import subprocess
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from homelab_commander.package_cli import Packages, run_update_job, self_update_operations
from homelab_commander.platform_webhooks import WebhookOutbox
from homelab_commander.webhook_self_update import collect


class SelfUpdateEventsTest(unittest.TestCase):
    def test_multiple_authoritative_outcomes_survive_overwritten_status(self):
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()

        with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as srv:
            root = Path(work)
            request = root / "update.request"
            repo = "private.example/commander"
            old, new = ("sha256:" + digit * 64 for digit in "ab")
            packages = Packages(root / "state", ())
            ref = repo + "@" + new
            packages._write({"mcp": {"current": repo + "@" + old, "current_id": old, "previous": None}})
            def job(responses):
                Packages(request, ())._write({"status": "queued", "image": ref})
                with patch.object(packages, "_identity", side_effect=lambda image: new if image == ref else image), \
                     patch.object(packages, "_compose"), patch("subprocess.check_output", side_effect=responses):
                    return run_update_job(packages, request, repo)
            self.assertEqual(job(["1"*64, new+" unhealthy", "2"*64, old+" healthy"])["status"], "rolled_back")
            self.assertEqual(job(["1"*64, new+" unhealthy", "2"*64, old+" unhealthy"])["status"], "rollback_failed")
            result=job(["1"*64, new+" healthy", subprocess.CalledProcessError(1,["config"])])
            self.assertEqual(result["status"], "healthy")
            self.assertEqual(result["companions"]["webhook-out"]["status"], "unconfirmed")
            self.assertEqual(result["companions"]["history"]["status"], "unconfirmed")
            stored=json.loads(request.with_suffix(".result").read_text())
            self.assertEqual(stored["status"], "healthy")
            self.assertEqual(stored["companions"], result["companions"])
            submit = self_update_operations({
                "HOMELAB_COMMANDER_SELF_UPDATE_QUEUE": str(request),
                "HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY": repo,
            })["write"][0][2]
            self.assertEqual(submit(new)["status"], "failed_before_switch")
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                box = WebhookOutbox(root / "webhooks.db", config=lambda: {
                    "sink": {"url": f"http://127.0.0.1:{srv.server_port}/",
                             "events": ["update.commander.succeeded", "update.commander.failed"]}})
                collect(box, request)
                while box.deliver_one():
                    pass
                collect(box, request)
                self.assertFalse(box.deliver_one())
                self.assertEqual(len(received), 4)
                self.assertEqual(len({event["event_id"] for event in received}), 4)
                failures = [e["data"] for e in received if e["event_type"].endswith(".failed")]
                self.assertEqual({e["rollback"] for e in failures}, {"confirmed", "failed", "not_needed"})
                successful = [e["data"] for e in received if e["event_type"].endswith(".succeeded")]
                self.assertEqual(successful, [{"component":"commander","target":"local","old_version":old,
                                              "candidate_version":new,"outcome":"succeeded"}])
                self.assertNotIn(repo, json.dumps(received))
                self.assertTrue(all(e["candidate_version"] == new for e in failures))
            finally:
                srv.shutdown()
                thread.join(timeout=3)
