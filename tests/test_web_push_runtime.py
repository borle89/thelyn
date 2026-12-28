"""Lifecycle, queue event and same approval-card contract, no production push."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from homelab_commander.web_push_runtime import bind_web_push
from homelab_commander.web_ui import make_server


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return bool(predicate())


class OperatorFixture:
    csrf = "fixture-csrf"
    def __init__(self):
        self.calls = 0
    def valid(self, values):
        self.calls += 1
        return False


class RuntimeTests(unittest.TestCase):
    def test_explicit_worker_lifecycle_cross_process_poll_and_no_session_touch(self):
        calls = []
        seen = threading.Event()
        queue, actor = object(), object()

        class PushFixture:
            def dispatch_pending(self, actual_queue, actual_actor, *, stopping, details):
                self_check.assertIs(actual_queue, queue)
                self_check.assertIs(actual_actor, actor)
                if not stopping():
                    calls.append(time.monotonic())
                    seen.set()
                return {"accepted": 0}
        self_check = self
        service = PushFixture()
        pages = SimpleNamespace(queue=queue, actor=actor, notification_details=lambda row, language: {})
        self.assertIsNone(bind_web_push(None, pages))
        self.assertIsNone(bind_web_push(service, None))
        worker = bind_web_push(service, pages, interval=.05)
        # Construction and a Web UI without explicit runtime injection never dispatch.
        self.assertFalse(worker.running)
        operator = OperatorFixture()
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                         push_service=service) as disabled:
            self.assertFalse(hasattr(disabled, "push_runtime"))
            idle = threading.Thread(target=disabled.serve_forever)
            idle.start()
            try:
                self.assertFalse(seen.wait(.08))
            finally:
                disabled.shutdown()
                idle.join(3)
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                         push_service=service, push_runtime=worker) as server:
            self.assertEqual(calls, [])
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                self.assertTrue(seen.wait(2))
                self.assertTrue(worker.running)
                self.assertTrue(wait_until(lambda: len(calls) >= 3))
                self.assertEqual(operator.calls, 0)  # worker did not call an HTTP session
            finally:
                server.shutdown()
                thread.join(3)
        self.assertFalse(worker.running)
        count = len(calls)
        time.sleep(.08)
        self.assertEqual(len(calls), count)
        self.assertEqual(operator.calls, 0)

    def test_immediate_wake_is_nonblocking_and_failure_recovers(self):
        calls = []
        ready = threading.Event()
        class PushFixture:
            def dispatch_pending(self, queue, actor, *, stopping, details):
                calls.append(time.monotonic())
                ready.set()
                if len(calls) == 1:
                    raise ValueError("private-endpoint-must-not-be-logged")
                return {"accepted": 1}
        worker = bind_web_push(PushFixture(), SimpleNamespace(queue=object(), actor=object(), notification_details=lambda row, language: {}), interval=30)
        from contextlib import redirect_stderr
        output = io.StringIO()
        with redirect_stderr(output):
            worker.start()
            try:
                self.assertTrue(ready.wait(2))
                started = time.monotonic()
                worker.notify_pending()
                self.assertLess(time.monotonic() - started, .2)
                self.assertTrue(wait_until(lambda: worker.last_result == {"accepted": 1}))
                self.assertEqual(len(calls), 2)
                self.assertEqual(worker.last_result, {"accepted": 1})
            finally:
                worker.stop()
        self.assertIn("dispatch unavailable", output.getvalue())
        self.assertNotIn("private-endpoint-must-not-be-logged", output.getvalue())
        self.assertFalse(worker.running)


HAS_STACK = all(importlib.util.find_spec(name) is not None for name in (
    "homelab_commander.semantic_approvals", "homelab_commander.web_policy", "pywebpush", "cryptography"))
HAS_MCP_FIXTURE = importlib.util.find_spec("test_semantic_approvals") is not None


@unittest.skipUnless(HAS_STACK and HAS_MCP_FIXTURE, "requires optional Web Push and semantic approval stack")
class ActualApprovalRuntime(unittest.TestCase):
    def test_actual_mcp_ask_event_encrypted_push_and_approval_card_anchor(self):
        import http_ece
        import requests
        from test_semantic_approvals import QueueContinuationTest, OPERATOR, CLIENT
        from test_web_push import browser_subscription
        from homelab_commander.web_policy import PolicyPages
        from homelab_commander.web_push import WebPush, _send_webpush

        fixture = QueueContinuationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        pages = PolicyPages(fixture.store, fixture.queue, OPERATOR)
        sub, key, auth = browser_subscription()
        sent = []
        delivered = threading.Event()
        class FakeEndpoint(requests.Session):
            def post(self, url, *args, **kwargs):
                sent.append((url, kwargs))
                response = requests.Response()
                response.status_code, response.url, response._content = 201, url, b""
                delivered.set()
                return response
        # The real Web Push library encrypts and signs; fake transport never connects.
        session = FakeEndpoint()
        self.addCleanup(session.close)
        push = WebPush(str(fixture.folder / "push"), "mailto:fixture@example.invalid",
                       clock=lambda: fixture.now, sender=lambda *args: _send_webpush(*args, session=session))
        push.subscribe(sub, "de")
        worker = bind_web_push(push, pages, interval=.1)
        class AuthenticatedFixture(OperatorFixture):
            def valid(self, values):
                self.calls += 1
                return values == ["Bearer existing-login"]
        operator = AuthenticatedFixture()
        import inspect
        policy_route = "policy_pages" in inspect.signature(make_server).parameters
        kwargs = {"policy_pages": pages} if policy_route else {}
        with make_server("127.0.0.1", 0, {"operations": []}, operator=operator,
                         push_service=push, push_runtime=worker, **kwargs) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                self.assertTrue(wait_until(lambda: worker.last_result is not None))
                self.assertEqual(sent, [])
                # Actual MCP server parks a request; no handler executes.
                job = fixture.request(fixture.server())
                # No explicit wake needed for a separate queue-writing process.
                self.assertTrue(delivered.wait(3))
                self.assertEqual(fixture.calls, [])
                self.assertEqual(fixture.queue.status(CLIENT, job)["state"], "waiting")
                payload = json.loads(http_ece.decrypt(sent[0][1]["data"], private_key=key,
                                                      auth_secret=auth, version="aes128gcm"))
                self.assertEqual(payload["type"], "approval_request")
                self.assertEqual(payload["language"], "de")
                self.assertEqual(payload["job_id"], job)
                self.assertIn("action", payload)
                self.assertIn("initiator", payload)
                self.assertIn('id="approval-' + job + '"', pages.approvals("fixture-csrf", "de"))
                # Same-process wake also preserves dedupe; approval stays untouched.
                worker.notify_pending()
                time.sleep(.25)
                self.assertEqual(len(sent), 1)
                self.assertEqual(fixture.queue.status(CLIENT, job)["state"], "waiting")
                self.assertEqual(operator.calls, 0)
                if policy_route:
                    from contextlib import closing
                    from http.client import HTTPConnection
                    # A notification anchor is client-side: the native request
                    # hits the authenticated /operator/approvals page itself.
                    def get(headers):
                        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as conn:
                            conn.request("GET", "/operator/approvals", headers=headers)
                            response = conn.getresponse()
                            return response.status, response.read()
                    self.assertEqual(get({})[0], 401)
                    status, body = get({"Authorization": "Bearer existing-login"})
                    self.assertEqual(status, 200)
                    self.assertIn(('id="approval-' + job + '"').encode(), body)
            finally:
                server.shutdown()
                thread.join(3)
        self.assertFalse(worker.running)
