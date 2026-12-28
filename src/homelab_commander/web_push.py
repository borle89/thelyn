"""Optional Web Push subscription state and delivery adapter for existing approvals.

The approval queue remains the only source of approval state. This adapter reads
its waiting() view and records only per-browser delivery receipts, never approves,
creates, claims or continues a job. No network request is made during subscription.
"""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

_JOB_ID = re.compile(r"[0-9a-f]{32}")
_B64 = re.compile(r"[A-Za-z0-9_-]+={0,2}")


def _encode(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(value, size):
    if not isinstance(value, str) or len(value) > 160 or not _B64.fullmatch(value):
        raise ValueError("Invalid browser subscription")
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if len(raw) != size:
        raise ValueError("Invalid browser subscription")
    return raw


def _endpoint(value):
    # Push subscriptions use HTTPS endpoint URLs. Do not fetch a subscription
    # endpoint on registration, infer provider-specific host restrictions, or
    # accept arbitrary notification content.
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() for c in value):
        raise ValueError("Invalid browser subscription")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.fragment):
        raise ValueError("Invalid browser subscription")
    _ = url.port
    return value


def _subject(value):
    if value == "" or value is None:
        return None
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError("Set the Web Push contact URI")
    if value.startswith("mailto:") and "@" in value[7:]:
        return value
    if value.startswith("https://"):
        return _endpoint(value)
    raise ValueError("Set the Web Push contact URI")


def _subscription(value):
    from cryptography.hazmat.primitives.asymmetric import ec
    if not isinstance(value, dict) or set(value) not in (
            {"endpoint", "keys"}, {"endpoint", "expirationTime", "keys"}):
        raise ValueError("Invalid browser subscription")
    keys = value["keys"]
    if not isinstance(keys, dict) or set(keys) != {"auth", "p256dh"}:
        raise ValueError("Invalid browser subscription")
    point = _decode(keys["p256dh"], 65)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    expiry = value.get("expirationTime")
    if expiry is not None and (type(expiry) not in (int, float) or not math.isfinite(expiry)):
        raise ValueError("Invalid browser subscription")
    return {"endpoint": _endpoint(value["endpoint"]),
            "keys": {"auth": _encode(_decode(keys["auth"], 16)), "p256dh": _encode(point)}}


def _keypair():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    public = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return _encode(private), _encode(public)


def _decode_private(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _send_webpush(subscription, payload, private_key, subject, ttl, *, session=None):
    """Standards library transport; never include URL, key or response body in errors."""
    import requests
    from pywebpush import WebPushException, WebPusher
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    class NoRedirectSession(requests.Session):
        def post(self, url, **kwargs):
            kwargs["allow_redirects"] = False
            return super().post(url, **kwargs)

    own = session is None
    session = session or NoRedirectSession()
    try:
        try:
            url = urlsplit(subscription["endpoint"])
            audience = f"{url.scheme}://{url.netloc}"
            claims = {"aud": audience, "exp": int(time.time()) + 12 * 60 * 60}
            if subject:
                claims["sub"] = subject
            encode_json = lambda value: _encode(json.dumps(value, separators=(",", ":")).encode())
            signed = encode_json({"typ": "JWT", "alg": "ES256"}) + "." + encode_json(claims)
            key = serialization.load_der_private_key(_decode_private(private_key), password=None)
            r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
            token = signed + "." + _encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
            public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            headers = {"Authorization": f"vapid t={token}, k={_encode(public)}"}
            response = WebPusher(subscription, requests_session=session).send(
                data=json.dumps(payload, separators=(",", ":")), headers=headers,
                ttl=ttl, timeout=10, content_encoding="aes128gcm")
            return response.status_code
        except WebPushException as exc:
            return exc.response.status_code if exc.response is not None else None
        except (requests.RequestException, OSError, ValueError):
            return None
    finally:
        if own:
            session.close()


class WebPush:
    """CE single-operator browser subscriptions and bounded delivery receipts."""

    def __init__(self, directory, subject, *, clock=time.time, sender=_send_webpush):
        self.subject = _subject(subject)
        self.clock = clock
        self.sender = sender
        directory = Path(directory)
        if not directory.is_absolute():
            raise ValueError("Web Push state directory must be absolute")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "web-push.sqlite3"
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS keypair (id INTEGER PRIMARY KEY CHECK(id=1), private TEXT, public TEXT);
                CREATE TABLE IF NOT EXISTS subscriptions
                  (id TEXT PRIMARY KEY, subscription TEXT NOT NULL, language TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries
                  (subscription_id TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                   job_id TEXT NOT NULL, expiry REAL NOT NULL, next_attempt REAL NOT NULL, sent INTEGER NOT NULL,
                   PRIMARY KEY(subscription_id, job_id));
            """)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT private, public FROM keypair WHERE id=1").fetchone()
            if row is None:
                row = _keypair()
                db.execute("INSERT INTO keypair VALUES(1, ?, ?)", row)
            self._private, self.public_key = row

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    @staticmethod
    def _id(endpoint):
        return hashlib.sha256(endpoint.encode()).hexdigest()

    def subscribe(self, subscription, language):
        if language not in ("en", "de"):
            raise ValueError("Invalid browser subscription")
        value = _subscription(subscription)
        identifier = self._id(value["endpoint"])
        with self._db() as db:
            db.execute("""INSERT INTO subscriptions VALUES(?, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET subscription=excluded.subscription, language=excluded.language""",
                       (identifier, json.dumps(value, separators=(",", ":")), language))
        return {"subscribed": True}

    def subscribed(self, endpoint):
        identifier = self._id(_endpoint(endpoint))
        with self._db() as db:
            return {"subscribed": db.execute("SELECT 1 FROM subscriptions WHERE id=?", (identifier,)).fetchone() is not None}

    def unsubscribe(self, endpoint):
        identifier = self._id(_endpoint(endpoint))
        with self._db() as db:
            db.execute("DELETE FROM subscriptions WHERE id=?", (identifier,))
        return {"subscribed": False}

    def _claim(self, identifier, job_id, expiry, now):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM subscriptions WHERE id=?", (identifier,)).fetchone() is None:
                return False
            cursor = db.execute("""INSERT INTO deliveries VALUES(?, ?, ?, ?, 0)
                ON CONFLICT(subscription_id, job_id) DO UPDATE SET next_attempt=excluded.next_attempt
                WHERE deliveries.sent=0 AND deliveries.next_attempt <= ?""",
                (identifier, job_id, expiry, now + 30, now))
            return cursor.rowcount == 1

    def dispatch_pending(self, queue, operator, *, stopping=lambda: False, details=None):
        """Trusted caller supplies the existing SemanticApprovalQueue + operator Actor.

        Send only waiting, unexpired jobs. The adapter never decides or claims a job. We
        persist one delivery receipt per subscription/job until the job expires.
        The 30-second claim prevents concurrent duplicate sends; a transient or
        unknown response can be retried after 60 seconds with the same job tag.
        """
        counts = {"accepted": 0, "retry": 0, "removed": 0}
        if stopping():
            return counts
        rows = queue.waiting(operator)
        now = self.clock()
        with self._db() as db:
            db.execute("DELETE FROM deliveries WHERE expiry <= ?", (now,))
            subscriptions = db.execute("SELECT id, subscription, language FROM subscriptions").fetchall()
        for row in rows:
            if stopping():
                return counts
            job = row.get("job_id")
            expiry = row.get("expires_at")
            if (row.get("state") != "waiting" or not isinstance(job, str) or not _JOB_ID.fullmatch(job)
                    or type(expiry) not in (int, float) or not math.isfinite(expiry)):
                continue
            for identifier, subscription, language in subscriptions:
                if stopping():
                    return counts
                now = self.clock()
                ttl = min(300, int(expiry - now))
                if ttl <= 0 or not self._claim(identifier, job, expiry, now):
                    continue
                value = json.loads(subscription)
                payload = {"type": "approval_request", "language": language, "job_id": job}
                if details is not None:
                    payload.update(details(row, language))
                try:
                    status = self.sender(value, payload, self._private, self.subject, ttl)
                except (OSError, ValueError):
                    status = None
                with self._db() as db:
                    if status in (404, 410):
                        db.execute("DELETE FROM subscriptions WHERE id=?", (identifier,))
                        counts["removed"] += 1
                    elif isinstance(status, int) and 200 <= status < 300:
                        db.execute("UPDATE deliveries SET sent=1 WHERE subscription_id=? AND job_id=?",
                                   (identifier, job))
                        counts["accepted"] += 1
                    else:
                        db.execute("UPDATE deliveries SET next_attempt=? WHERE subscription_id=? AND job_id=?",
                                   (self.clock() + 60, identifier, job))
                        counts["retry"] += 1
        return counts


def from_env(environ=None):
    env = os.environ if environ is None else environ
    directory = env.get("HOMELAB_COMMANDER_WEB_PUSH_STATE")
    if not directory:
        return None
    # Optional dependency: ordinary Web UI remains available without it.
    import pywebpush  # noqa: F401
    return WebPush(directory, env.get("HOMELAB_COMMANDER_WEB_PUSH_SUBJECT", ""))
