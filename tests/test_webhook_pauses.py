from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from homelab_commander import platform_webhooks, webhook_pauses
from homelab_commander.policy_runtime import Actor, Role, PolicyStore, PolicyStateError


class PauseWebhookTests(unittest.TestCase):
    def test_committed_pause_stop_expiry_and_restart(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []
            class Receiver(BaseHTTPRequestHandler):
                def log_message(self, *_): pass
                def do_POST(self):
                    calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                    self.send_response(202)
                    self.end_headers()
            receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
            thread = Thread(target=receiver.serve_forever)
            thread.start()
            try:
                now = [1800000000]
                clock = lambda: now[0]
                store = PolicyStore(root/"policy.sqlite3", clock=clock)
                actor = Actor("operator", Role.OPERATOR)
                old = store.start_pause(actor, 0, 60)
                config = {"receiver":{"url":f"http://127.0.0.1:{receiver.server_port}/notify",
                                      "events":["approval.pause_started","approval.pause_ended"]}}
                box = platform_webhooks.WebhookOutbox(root/"outbox.sqlite3", config=lambda: config, clock=clock)
                self.assertEqual(webhook_pauses.collect(box, store.path), "seeded")
                self.assertFalse(box.deliver_one())
                stopped = store.stop_pause(actor, old.revision)
                pause = store.start_pause(actor, stopped.revision, 60)
                with self.assertRaises(PermissionError):
                    store.start_pause(Actor("client", Role.EXTERNAL), pause.revision, 10)
                with self.assertRaises(PolicyStateError):
                    store.stop_pause(actor, stopped.revision)
                webhook_pauses.collect(box, store.path)
                self.assertTrue(box.deliver_one())
                self.assertFalse(box.deliver_one())
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["event_type"], "approval.pause_started")
                now[0] += 12
                stop = store.stop_pause(actor, pause.revision)
                # Reopen both stores, including after the pause ended.
                store = PolicyStore(store.path, clock=clock)
                box = platform_webhooks.WebhookOutbox(box.path, config=lambda: config, clock=clock)
                webhook_pauses.collect(box, store.path)
                self.assertTrue(box.deliver_one())
                self.assertEqual(calls[1]["event_type"], "approval.pause_ended")
                self.assertEqual(calls[0]["data"]["pause_id"], calls[1]["data"]["pause_id"])
                self.assertEqual(calls[1]["occurred_at"], calls[1]["data"]["ended_at"])
                next_pause = store.start_pause(actor, stop.revision, 30)
                now[0] += 45
                self.assertFalse(store.snapshot().pause_active(now[0]))
                webhook_pauses.collect(box, store.path)
                while box.deliver_one(): pass
                self.assertEqual(len(calls), 4)
                calls[2:] = sorted(calls[2:], key=lambda x: x["occurred_at"])
                self.assertEqual([x["event_type"] for x in calls],
                                 ["approval.pause_started","approval.pause_ended"]*2)
                self.assertEqual(calls[2]["data"]["pause_id"], calls[3]["data"]["pause_id"])
                self.assertNotEqual(calls[0]["data"]["pause_id"], calls[2]["data"]["pause_id"])
                self.assertEqual(calls[3]["data"]["ended_at"], calls[2]["data"]["ends_at"])
                self.assertEqual(store.snapshot().revision, next_pause.revision)
                webhook_pauses.collect(box, store.path)
                self.assertFalse(box.deliver_one())
            finally:
                receiver.shutdown()
                thread.join(3)
                receiver.server_close()
