"""Optional subscription state and encrypted delivery fixtures. No live push."""
import base64
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from homelab_commander.web_push import WebPush, _send_webpush

HAS_CRYPTO = importlib.util.find_spec("cryptography") is not None
HAS_PUSH = importlib.util.find_spec("pywebpush") is not None


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def browser_subscription(endpoint="https://push.invalid/subscription-capability"):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = ec.generate_private_key(ec.SECP256R1())
    auth = bytes(range(16))
    sub = {"endpoint": endpoint, "expirationTime": None,
           "keys": {"auth": b64(auth), "p256dh": b64(key.public_key().public_bytes(
               Encoding.X962, PublicFormat.UncompressedPoint))}}
    return sub, key, auth


class WaitingQueue:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
    def waiting(self, actor):
        self.calls.append(actor)
        return self.rows


@unittest.skipUnless(HAS_CRYPTO, "optional cryptography not installed")
class PushStateTests(unittest.TestCase):
    def test_persistent_key_subscriptions_dedupe_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [1000]
            sent = []
            def sender(sub, payload, private, subject, ttl):
                sent.append((sub, payload, ttl))
                return 201
            instance = WebPush(tmp, "mailto:fixture@example.invalid", clock=lambda: now[0], sender=sender)
            sub, _, _ = browser_subscription()
            instance.subscribe(sub, "de")
            self.assertEqual(sent, [])  # registration makes no external request
            pub = instance.public_key
            reopened = WebPush(tmp, "mailto:fixture@example.invalid", clock=lambda: now[0], sender=sender)
            self.assertEqual(reopened.public_key, pub)
            reopened.subscribe(sub, "de")
            job = "a" * 32
            queue = WaitingQueue([
                {"job_id": job, "state": "waiting", "expires_at": 1050, "target": "private-target",
                 "actor": {"identity": "private-actor"}, "operation_id": "private-operation"},
                {"job_id": "b" * 32, "state": "approved", "expires_at": 1050},
                {"job_id": "c" * 32, "state": "waiting", "expires_at": 999},
                {"job_id": "malformed", "state": "waiting", "expires_at": 1050},
            ])
            operator = object()
            self.assertEqual(reopened.dispatch_pending(queue, operator), {"accepted": 1, "retry": 0, "removed": 0})
            self.assertEqual(queue.calls, [operator])
            self.assertEqual(sent[0][1], {"type": "approval_request", "language": "de", "job_id": job})
            self.assertEqual(sent[0][2], 50)
            self.assertEqual(reopened.dispatch_pending(queue, operator)["accepted"], 0)
            again = WebPush(tmp, "mailto:fixture@example.invalid", clock=lambda: now[0], sender=sender)
            self.assertEqual(again.dispatch_pending(queue, operator)["accepted"], 0)
            self.assertEqual(len(sent), 1)
            again.unsubscribe(sub["endpoint"])
            self.assertEqual(again.dispatch_pending(queue, operator)["accepted"], 0)

    def test_transient_retry_and_gone_subscription(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [1000]
            statuses = iter([503, 410])
            sent = []
            def sender(*args):
                sent.append(args[1])
                return next(statuses)
            instance = WebPush(tmp, "https://thelyn.invalid/contact", clock=lambda: now[0], sender=sender)
            sub, _, _ = browser_subscription()
            instance.subscribe(sub, "en")
            queue = WaitingQueue([{"job_id": "d" * 32, "state": "waiting", "expires_at": 1300}])
            self.assertEqual(instance.dispatch_pending(queue, None)["retry"], 1)
            self.assertEqual(instance.dispatch_pending(queue, None)["retry"], 0)
            now[0] += 60
            self.assertEqual(instance.dispatch_pending(queue, None)["removed"], 1)
            self.assertEqual(instance.dispatch_pending(queue, None)["removed"], 0)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0], sent[1])  # browser tag deduplicates unknown-result retry

    @unittest.skipUnless(importlib.util.find_spec("homelab_commander.semantic_approvals"), "requires semantic approval queue")
    def test_actual_semantic_queue_is_read_only_for_delivery(self):
        from homelab_commander.approvals import params_digest
        from homelab_commander.policy_runtime import Actor, Request, Role, Scope
        from homelab_commander.semantic_approvals import SemanticApprovalQueue, ContinuationError
        with tempfile.TemporaryDirectory() as tmp:
            now = lambda: 1000
            client = Actor("client:fixture", Role.EXTERNAL)
            operator = Actor("operator:fixture", Role.OPERATOR)
            queue = SemanticApprovalQueue(Path(tmp) / "queue.sqlite", clock=now)
            parameters = {"fixture-argument": "private"}
            request = Request(client, Scope.CONNECTED_SYSTEM, "fixture.start", "private-target",
                              params_digest(parameters), ("service.start",))
            job = queue.park(request, parameters)
            sent = []
            store = WebPush(tmp, "mailto:fixture@example.invalid", clock=now,
                            sender=lambda sub, payload, *_: sent.append(payload) or 201)
            sub, _, _ = browser_subscription()
            store.subscribe(sub, "de")
            with self.assertRaises(ContinuationError):
                store.dispatch_pending(queue, client)
            self.assertEqual(sent, [])
            self.assertEqual(store.dispatch_pending(queue, operator)["accepted"], 1)
            self.assertEqual(sent, [{"type": "approval_request", "language": "de", "job_id": job}])
            self.assertEqual(queue.status(client, job)["state"], "waiting")
            queue.decide(operator, job, approve=True)
            self.assertEqual(store.dispatch_pending(queue, operator)["accepted"], 0)
            self.assertEqual(queue.status(client, job)["state"], "approved")

    def test_optional_subject_and_subscription_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WebPush(tmp, "")
            sub, _, _ = browser_subscription()
            self.assertIsNone(store.subject)
            self.assertEqual(store.subscribed(sub["endpoint"]), {"subscribed": False})
            store.subscribe(sub, "en")
            self.assertEqual(store.subscribed(sub["endpoint"]), {"subscribed": True})
            store.unsubscribe(sub["endpoint"])
            self.assertEqual(store.subscribed(sub["endpoint"]), {"subscribed": False})
            self.assertEqual(WebPush(tmp, "https://example.invalid/contact/team").subject,
                             "https://example.invalid/contact/team")

    def test_no_subject_vapid_signature_with_transport_fixture(self):
        import sys
        import types
        from unittest.mock import patch
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        captured = {}
        class FakePusher:
            def __init__(self, subscription, requests_session):
                captured["subscription"] = subscription
            def send(self, **kwargs):
                captured.update(kwargs)
                return types.SimpleNamespace(status_code=201)
        class FakeException(Exception):
            pass
        fake = types.SimpleNamespace(WebPusher=FakePusher, WebPushException=FakeException)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"pywebpush": fake}):
            store = WebPush(tmp, "")
            sub, _, _ = browser_subscription()
            self.assertEqual(_send_webpush(sub, {"type": "approval_request"}, store._private,
                                           None, 60, session=object()), 201)
            fields = dict(piece.strip().split("=", 1) for piece in
                          captured["headers"]["Authorization"][6:].split(","))
            head, claims, signature = fields["t"].split(".")
            decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            self.assertEqual(json.loads(decode(claims))["aud"], "https://push.invalid")
            self.assertNotIn("sub", json.loads(decode(claims)))
            sig = decode(signature)
            public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode(fields["k"]))
            public.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                          (head + "." + claims).encode(), ec.ECDSA(hashes.SHA256()))
            self.assertEqual(fields["k"], store.public_key)

    def test_invalid_subscription_without_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WebPush(tmp, "mailto:fixture@example.invalid", sender=lambda *_: self.fail("unexpected send"))
            sub, _, _ = browser_subscription()
            for invalid in (
                {**sub, "endpoint": "http://push.invalid/x"},
                {**sub, "endpoint": "https://name:secret@push.invalid/x"},
                {**sub, "keys": {"p256dh": "broken", "auth": sub["keys"]["auth"]}},
            ):
                with self.assertRaises(ValueError):
                    store.subscribe(invalid, "en")


@unittest.skipUnless(HAS_CRYPTO and HAS_PUSH, "optional Web Push dependencies not installed")
class EncryptedDeliveryTest(unittest.TestCase):
    def test_real_encryption_and_vapid_to_fake_push_endpoint(self):
        import http_ece
        import requests
        with tempfile.TemporaryDirectory() as tmp:
            # Exercise the actual library through a fake transport endpoint, never network.
            captured = []
            class CaptureSession(requests.Session):
                def post(self, url, *args, **kwargs):
                    captured.append((url, kwargs))
                    response = requests.Response()
                    response.status_code = 201
                    response.url = url
                    response._content = b""
                    return response
            session = CaptureSession()
            store = WebPush(tmp, "mailto:fixture@example.invalid",
                            sender=lambda *args: _send_webpush(*args, session=session))
            sub, key, auth = browser_subscription()
            store.subscribe(sub, "en")
            job = "e" * 32
            queue = WaitingQueue([{"job_id": job, "state": "waiting",
                                   "expires_at": store.clock() + 120, "arguments": "secret-fixture"}])
            self.assertEqual(store.dispatch_pending(queue, None)["accepted"], 1)
            self.assertEqual(len(captured), 1)
            endpoint, values = captured[0]
            self.assertEqual(endpoint, sub["endpoint"])
            headers = dict((k.lower(), v) for k, v in values["headers"].items())
            self.assertEqual(headers["content-encoding"], "aes128gcm")
            self.assertTrue(headers["authorization"].startswith("vapid "))
            # Independently validate the VAPID audience, subject and signature.
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
            fields = dict(piece.strip().split("=", 1) for piece in headers["authorization"][6:].split(","))
            self.assertEqual(fields["k"], store.public_key)
            jwt_head, jwt_claims, jwt_sig = fields["t"].split(".")
            decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            claims = json.loads(decode(jwt_claims))
            self.assertEqual(claims["aud"], "https://push.invalid")
            self.assertEqual(claims["sub"], "mailto:fixture@example.invalid")
            signature = decode(jwt_sig)
            self.assertEqual(len(signature), 64)
            public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode(fields["k"]))
            public.verify(encode_dss_signature(int.from_bytes(signature[:32], "big"),
                                               int.from_bytes(signature[32:], "big")),
                          (jwt_head + "." + jwt_claims).encode(), ec.ECDSA(hashes.SHA256()))
            self.assertGreater(int(headers["ttl"]), 0)
            self.assertLessEqual(int(headers["ttl"]), 120)
            body = values["data"]
            self.assertNotIn(job.encode(), body)
            payload = json.loads(http_ece.decrypt(body, private_key=key, auth_secret=auth, version="aes128gcm"))
            self.assertEqual(payload, {"type": "approval_request", "language": "en", "job_id": job})
            self.assertEqual(store.dispatch_pending(queue, None)["accepted"], 0)
            session.close()

    def test_real_library_without_contact_and_transport_failures(self):
        import http_ece
        import requests
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            store = WebPush(tmp, "")
            sub, key, auth = browser_subscription()
            captured = []
            class CaptureSession(requests.Session):
                def post(self, url, **kwargs):
                    captured.append(kwargs)
                    response = requests.Response()
                    response.status_code, response.url, response._content = 201, url, b""
                    return response
            with CaptureSession() as session:
                self.assertEqual(_send_webpush(sub, {"fixture": "value"}, store._private,
                                               None, 60, session=session), 201)
            headers = {k.lower(): v for k, v in captured[0]["headers"].items()}
            jwt = headers["authorization"].split("t=", 1)[1].split(",", 1)[0]
            claims = jwt.split(".")[1]
            self.assertNotIn("sub", json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4))))
            self.assertEqual(json.loads(http_ece.decrypt(captured[0]["data"], private_key=key,
                                                        auth_secret=auth, version="aes128gcm")),
                             {"fixture": "value"})
            def redirect(session, url, **kwargs):
                self.assertFalse(kwargs["allow_redirects"])
                response = requests.Response()
                response.status_code, response.url, response._content = 302, url, b""
                return response
            with patch.object(requests.Session, "post", redirect):
                self.assertEqual(_send_webpush(sub, {}, store._private, None, 60), 302)
            with patch.object(requests.Session, "post", side_effect=requests.ConnectionError("fixture")):
                self.assertIsNone(_send_webpush(sub, {}, store._private, None, 60))
