"""Actual watchdog transition evidence reaches the normal outgoing HTTP outbox."""
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "recovery"))
from watchdog import tick
from turnback_events import record
from homelab_commander.platform_webhooks import WebhookOutbox
from homelab_commander.webhook_turnback import collect


class PlatformWatchdogEvents(unittest.TestCase):
    def test_confirmed_outage_and_return_are_real_HTTP_events(self):
        received = []
        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()
            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipts = root / "receipts"
            receipts.mkdir()
            emit = partial(record, directory=receipts)
            state = root / "watchdog.json"
            starts = []
            def start():
                starts.append(True)
                return False
            for _ in range(2):
                tick(state, lambda: False, start, emit_platform=emit)
            self.assertEqual(list(receipts.glob("*.json")), [])
            tick(state, lambda: False, start, emit_platform=emit)
            tick(state, lambda: False, start, emit_platform=emit)
            self.assertEqual(len(list(receipts.glob("*.json"))), 1)
            tick(state, lambda: True, start, emit_platform=emit)
            tick(state, lambda: True, start, emit_platform=emit)
            self.assertEqual(len(list(receipts.glob("*.json"))), 2)
            url = "http://127.0.0.1:%d/sink" % server.server_port
            box = WebhookOutbox(root / "outbox.sqlite", config=lambda: {
                "sink": {"url": url, "events": ["platform.incident", "platform.resolved"]}})
            collect(box, receipts)
            collect(box, receipts)
            while box.deliver_one():
                pass
            self.assertEqual(len(received), 2)
            by_type = {event["event_type"]: event for event in received}
            self.assertEqual(set(by_type), {"platform.incident", "platform.resolved"})
            self.assertEqual(by_type["platform.incident"]["data"]["incident_id"],
                             by_type["platform.resolved"]["data"]["incident_id"])
            self.assertTrue(starts)
            self.assertEqual(by_type["platform.resolved"]["data"]["scope"], "commander.endpoint")

    def test_receipt_unavailable_then_recovers_without_inventing_second_incident(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipts = root / "not-yet-available"
            emit = partial(record, directory=receipts)
            state = root / "watchdog.json"
            for _ in range(3):
                tick(state, lambda: False, lambda: False, emit_platform=emit)
            tick(state, lambda: True, lambda: False, emit_platform=emit)
            self.assertEqual(len(json.loads(state.read_text())["pending_platform_events"]), 2)
            receipts.mkdir()
            tick(state, lambda: True, lambda: False, emit_platform=emit)
            tick(state, lambda: True, lambda: False, emit_platform=emit)
            events = sorted((json.loads(p.read_text()) for p in receipts.glob("*.json")),
                            key=lambda x: x["occurred"])
            self.assertEqual([x["kind"] for x in events], ["platform.incident", "platform.resolved"])
            self.assertEqual(events[0]["data"]["incident_id"], events[1]["data"]["incident_id"])
            self.assertNotIn("pending_platform_events", json.loads(state.read_text()))


if __name__ == "__main__":
    unittest.main()
