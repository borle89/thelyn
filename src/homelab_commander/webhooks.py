"""Authenticated inbound receipts and inert webhook inbox; no workflow dispatch."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import threading
from uuid import uuid4

from .credentials import resolve_token
from .gitea import GiteaError
from .proxmox import ProxmoxError, _private_file

CONFIG = "HOMELAB_COMMANDER_WEBHOOKS_CONFIG"
MAX_BODY = 64 * 1024
MAX_PAGE = 100
_ROUTE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_HEADER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
_DELIVERY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_EVENT = re.compile(r"[a-f0-9]{32}")
_HEX = re.compile(r"[a-fA-F0-9]{64}")


class WebhookError(GiteaError):
    """Fixed webhook error, never containing credential or request values."""


class DeliveryConflict(WebhookError):
    """The same delivery identifier already belongs to different bytes."""


@dataclass(frozen=True)
class Route:
    max_body: int
    auth: str | None
    credential_ref: str | None
    signature_header: str
    delivery_header: str
    monitoring: dict | None = None


@dataclass(frozen=True)
class Settings:
    inbox: Path
    routes: dict[str, Route]
    retention_days: int = 30


def load_settings(environ=None, *, allow_empty=False) -> Settings:
    env = os.environ if environ is None else environ
    file = env.get(CONFIG)
    if not file:
        raise WebhookError("Webhook configuration unavailable")
    try:
        raw = json.loads(_private_file(Path(file), None))
        if (not isinstance(raw, dict) or (not {"inbox", "routes"} <= set(raw) or set(raw) - {"inbox", "routes", "retention_days"})
                or not isinstance(raw["inbox"], str) or not Path(raw["inbox"]).is_absolute()
                or not isinstance(raw["routes"], dict) or (not allow_empty and not raw["routes"])):
            raise ValueError
        retention_days = raw.get("retention_days", 30)
        if type(retention_days) is not int or not 1 <= retention_days <= 36500:
            raise ValueError
        routes = {}
        for name, options in raw["routes"].items():
            if (not _ROUTE.fullmatch(name) or not isinstance(options, dict)
                    or set(options) - {"auth", "max_body", "delivery_header", "monitoring"}):
                raise ValueError
            max_body = options.get("max_body", MAX_BODY)
            delivery_header = options.get("delivery_header", "X-Commander-Delivery")
            if (type(max_body) is not int or not 1 <= max_body <= MAX_BODY
                    or not isinstance(delivery_header, str) or not _HEADER.fullmatch(delivery_header)
                    or delivery_header.lower() in {"authorization", "content-length", "transfer-encoding"}):
                raise ValueError
            auth = options.get("auth")
            kind = ref = None
            signature_header = "X-Commander-Signature"
            if auth is not None:
                if (not isinstance(auth, dict) or not {"kind", "credential_ref"} <= set(auth)
                        or set(auth) - {"kind", "credential_ref", "signature_header"}):
                    raise ValueError
                kind, ref = auth["kind"], auth["credential_ref"]
                signature_header = auth.get("signature_header", signature_header)
                if (kind not in ("bearer", "hmac-sha256") or not isinstance(ref, str) or not _REF.fullmatch(ref)
                        or ("signature_header" in auth and kind != "hmac-sha256")
                        or not isinstance(signature_header, str) or not _HEADER.fullmatch(signature_header)
                        or signature_header.lower() in {"authorization", "content-length",
                                                        "transfer-encoding", delivery_header.lower()}):
                    raise ValueError
            from .monitoring_templates import validate_monitoring_config
            monitoring = validate_monitoring_config(options.get("monitoring"))
            routes[name] = Route(max_body, kind, ref, signature_header, delivery_header, monitoring)
        return Settings(Path(raw["inbox"]), routes, retention_days)
    except (OSError, ValueError, UnicodeError, ProxmoxError, RecursionError):
        raise WebhookError("Invalid webhook configuration") from None


def _check_path(path: Path) -> None:
    parent = path.parent.lstat()
    file = path.lstat()
    uid = os.geteuid()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != uid or parent.st_mode & 0o077
            or not stat.S_ISREG(file.st_mode) or file.st_uid != uid or file.st_mode & 0o077):
        raise WebhookError("Webhook inbox must be in a private local directory")


class Inbox:
    """One local SQLite database. Only the listener writes, MCP opens read-only."""

    def __init__(self, path: Path):
        self.path = path

    def initialize(self) -> None:
        directory = self.path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise WebhookError("Webhook inbox directory is not private")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    route TEXT NOT NULL, seq INTEGER NOT NULL,
                    id TEXT NOT NULL UNIQUE, received_at TEXT NOT NULL,
                    bytes INTEGER NOT NULL, digest BLOB NOT NULL,
                    delivery TEXT, body BLOB NOT NULL,
                    PRIMARY KEY(route, seq), UNIQUE(route, delivery)
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS retention_status (id INTEGER PRIMARY KEY CHECK(id=1), last_success TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS event_retention (route TEXT PRIMARY KEY, high_seq INTEGER NOT NULL, expired_through INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO event_retention(route, high_seq) SELECT route, MAX(seq) FROM events WHERE 1 GROUP BY route ON CONFLICT(route) DO UPDATE SET high_seq=MAX(high_seq, excluded.high_seq)")

    def prune(self, settings, *, now=None):
        """Delete expired monitoring receipts and record lost cursors atomically."""
        now = now or datetime.now(timezone.utc)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for route, config in settings.routes.items():
                if not config.monitoring:
                    continue
                params = (route, now.isoformat(), settings.retention_days)
                high = db.execute("SELECT MAX(seq) FROM events WHERE route=? AND julianday(received_at) < julianday(?) - ?", params).fetchone()[0]
                if high is not None:
                    db.execute("INSERT INTO event_retention(route, high_seq, expired_through) VALUES(?,?,?) ON CONFLICT(route) DO UPDATE SET high_seq=MAX(high_seq, excluded.high_seq), expired_through=MAX(expired_through, excluded.expired_through)", (route, high, high))
                    db.execute("DELETE FROM events WHERE route=? AND julianday(received_at) < julianday(?) - ?", params)
            db.execute("INSERT INTO retention_status VALUES(1, ?) ON CONFLICT(id) DO UPDATE SET last_success=excluded.last_success", (now.isoformat(),))

    @staticmethod
    def gap(db, route, after):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_retention'").fetchone():
            return {"cursor_expired": False, "expired_through": 0}
        row = db.execute("SELECT expired_through FROM event_retention WHERE route=?", (route,)).fetchone()
        high = row[0] if row else 0
        return {"cursor_expired": after < high, "expired_through": high}

    def _connect(self, *, read_only=False):
        _check_path(self.path)
        mode = "ro" if read_only else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _receipt(row):
        return {key: row[key] for key in ("id", "route", "seq", "received_at", "bytes")}

    def append(self, route: str, delivery: str | None, body: bytes):
        """Return (receipt, duplicate). Do not acknowledge before SQLite commits."""
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            digest = sha256(body).digest()
            if delivery is not None:
                prior = db.execute("SELECT id, route, seq, received_at, bytes, digest "
                                   "FROM events WHERE route=? AND delivery=?", (route, delivery)).fetchone()
                if prior is not None:
                    if not hmac.compare_digest(prior["digest"], digest):
                        raise DeliveryConflict("Delivery identifier already used")
                    return self._receipt(prior), True
            seq = db.execute("SELECT MAX(COALESCE((SELECT high_seq FROM event_retention WHERE route=?), 0), COALESCE((SELECT MAX(seq) FROM events WHERE route=?), 0)) + 1", (route, route)).fetchone()[0]
            db.execute("INSERT INTO event_retention(route, high_seq) VALUES(?,?) ON CONFLICT(route) DO UPDATE SET high_seq=excluded.high_seq", (route, seq))
            event = {"id": uuid4().hex, "route": route, "seq": seq,
                     "received_at": datetime.now(timezone.utc).isoformat(), "bytes": len(body)}
            db.execute("INSERT INTO events(route, seq, id, received_at, bytes, digest, delivery, body) "
                       "VALUES(:route,:seq,:id,:received_at,:bytes,:digest,:delivery,:body)",
                       {**event, "digest": digest, "delivery": delivery, "body": body})
            return event, False

    def read(self, route: str, event_id: str):
        with closing(self._connect(read_only=True)) as db:
            row = db.execute("SELECT id, route, seq, received_at, bytes FROM events WHERE route=? AND id=?",
                             (route, event_id)).fetchone()
        return self._receipt(row) if row is not None else None

    def list(self, route: str, after: int, limit: int):
        with closing(self._connect(read_only=True)) as db:
            db.execute("BEGIN")
            gap = self.gap(db, route, after)
            rows = db.execute("SELECT id, route, seq, received_at, bytes FROM events WHERE route=? AND seq>? "
                              "ORDER BY seq LIMIT ?", (route, after, limit + 1)).fetchall()
        return {**gap, "last_scanned": rows[min(len(rows), limit) - 1]["seq"] if rows else after,
                "events": [self._receipt(row) for row in rows[:limit]],
                "next_after": rows[limit - 1]["seq"] if len(rows) > limit else None}


def _retention_worker(inbox, settings, reload_settings, stop):
    while not stop.is_set():
        try:
            current = reload_settings() if reload_settings else settings
            if current.inbox == settings.inbox:
                inbox.prune(current)
        except (OSError, sqlite3.Error, ValueError, WebhookError):
            pass  # Retry on the next interval; receipts remain available.
        stop.wait(3600)


def _start_retention(inbox, settings, reload_settings):
    stop = threading.Event()
    threading.Thread(target=_retention_worker, args=(inbox, settings, reload_settings, stop), daemon=True).start()
    return stop


class Receiver(HTTPServer):
    """A small listener; deploy behind an ingress with request concurrency limits."""
    settings: Settings
    inbox: Inbox

    def __init__(self, address, settings, *, resolve=resolve_token, reload_settings=None):
        self.settings = settings
        self.reload_settings = reload_settings
        self.inbox = Inbox(settings.inbox)
        self.inbox.initialize()
        self.resolve = resolve
        super().__init__(address, Handler)
        self._retention_stop = _start_retention(self.inbox, settings, reload_settings)

    def server_close(self):
        self._retention_stop.set()
        super().server_close()

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address


class Handler(BaseHTTPRequestHandler):
    server: Receiver

    def log_message(self, _format, *_args):
        # BaseHTTPRequestHandler would log caller-controlled request lines.
        return

    def _json(self, status, value):
        body = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, amount):
        remaining = amount
        result = bytearray()
        deadline = time.monotonic() + 5.0
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise TimeoutError
            self.connection.settimeout(timeout)
            block = self.rfile.read1(min(4096, remaining))
            if not block:
                raise EOFError
            result.extend(block)
            remaining -= len(block)
        self.connection.settimeout(5)
        return bytes(result)

    def do_POST(self):  # noqa: N802 - standard-library protocol method
        match = re.fullmatch(r"/webhooks/([a-z0-9][a-z0-9_-]{0,62})", self.path)
        route = match[1] if match else None
        try:
            current = self.server.reload_settings() if self.server.reload_settings else self.server.settings
            if current.inbox != self.server.settings.inbox:
                raise WebhookError("Webhook inbox changed; restart required")
            settings = current.routes.get(route)
        except (OSError, ValueError, WebhookError):
            return self._json(503, {"error": "configuration-unavailable"})
        if settings is None:
            return self._json(404, {"error": "unknown-route"})
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            return self._json(400, {"error": "invalid-content-length"})
        amount = int(lengths[0])
        if amount > settings.max_body:
            return self._json(413, {"error": "body-too-large"})
        deliveries = self.headers.get_all(settings.delivery_header) or []
        if len(deliveries) > 1 or (deliveries and not _DELIVERY.fullmatch(deliveries[0])):
            return self._json(400, {"error": "invalid-delivery"})
        supplied = None
        if settings.auth is not None:
            name = "Authorization" if settings.auth == "bearer" else settings.signature_header
            values = self.headers.get_all(name) or []
            if len(values) != 1:
                return self._json(401, {"error": "not-authenticated"})
            supplied = values[0]
            try:
                token = self.server.resolve(settings.credential_ref).encode("utf-8")
            except (OSError, ValueError, ProxmoxError, UnicodeError):
                return self._json(503, {"error": "credential-unavailable"})
            if settings.auth == "bearer":
                if not hmac.compare_digest(supplied.encode("utf-8"), b"Bearer " + token):
                    return self._json(401, {"error": "not-authenticated"})
            else:
                supplied = supplied.removeprefix("sha256=")
                if not _HEX.fullmatch(supplied):
                    return self._json(401, {"error": "not-authenticated"})
        try:
            body = self._read_body(amount)
        except (OSError, EOFError):
            return self._json(400, {"error": "incomplete-body"})
        if settings.auth == "hmac-sha256" and not hmac.compare_digest(
                supplied.lower(), hmac.new(token, body, sha256).hexdigest()):
            return self._json(401, {"error": "not-authenticated"})
        try:
            receipt, duplicate = self.server.inbox.append(route, deliveries[0] if deliveries else None, body)
        except DeliveryConflict:
            return self._json(409, {"error": "delivery-conflict"})
        except (WebhookError, OSError, sqlite3.Error):
            return self._json(503, {"error": "inbox-unavailable"})
        return self._json(200 if duplicate else 202, {"receipt": receipt, "duplicate": duplicate})


def embedded_receiver(settings: Settings, authority: str, *, resolve=resolve_token, reload_settings=None):
    """Serve the existing inbox contract on the configured HTTP gateway."""
    import asyncio

    from starlette.requests import Request, ClientDisconnect
    from starlette.responses import JSONResponse

    inbox = Inbox(settings.inbox)
    inbox.initialize()
    _start_retention(inbox, settings, reload_settings)

    async def receive_webhook(scope, receive, send):
        request = Request(scope, receive)
        match = re.fullmatch(r"/webhooks/([a-z0-9][a-z0-9_-]{0,62})", scope["path"])
        route = match[1] if match else None
        async def reply(status, value):
            await JSONResponse(value, status_code=status, headers={"Cache-Control": "no-store"})(scope, receive, send)

        try:
            current = await asyncio.to_thread(reload_settings) if reload_settings else settings
            if current.inbox != settings.inbox:
                raise WebhookError("Webhook inbox changed; restart required")
            config = current.routes.get(route)
        except (OSError, ValueError, WebhookError):
            return await reply(503, {"error": "configuration-unavailable"})
        hosts = request.headers.getlist("host")
        if (len(hosts) != 1 or hosts[0].lower().removesuffix(":443") != authority.lower().removesuffix(":443")
                or config is None or config.auth is None or scope.get("query_string")):
            return await reply(404, {"error": "unknown-route"})
        if request.method != "POST":
            return await reply(405, {"error": "method-not-allowed"})
        lengths = request.headers.getlist("content-length")
        if (request.headers.getlist("transfer-encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
            return await reply(400, {"error": "invalid-content-length"})
        amount = int(lengths[0])
        if amount > config.max_body:
            return await reply(413, {"error": "body-too-large"})
        deliveries = request.headers.getlist(config.delivery_header)
        if len(deliveries) > 1 or (deliveries and not _DELIVERY.fullmatch(deliveries[0])):
            return await reply(400, {"error": "invalid-delivery"})
        name = "Authorization" if config.auth == "bearer" else config.signature_header
        values = request.headers.getlist(name)
        if len(values) != 1:
            return await reply(401, {"error": "not-authenticated"})
        supplied = values[0]
        try:
            token = (await asyncio.to_thread(resolve, config.credential_ref)).encode("utf-8")
        except (OSError, ValueError, ProxmoxError, UnicodeError):
            return await reply(503, {"error": "credential-unavailable"})
        if config.auth == "bearer":
            if not hmac.compare_digest(supplied.encode("utf-8"), b"Bearer " + token):
                return await reply(401, {"error": "not-authenticated"})
        else:
            supplied = supplied.removeprefix("sha256=")
            if not _HEX.fullmatch(supplied):
                return await reply(401, {"error": "not-authenticated"})
        data = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(chunk) > amount - len(data):
                        return await reply(400, {"error": "invalid-content-length"})
                    data.extend(chunk)
        except (ClientDisconnect, TimeoutError):
            return await reply(400, {"error": "incomplete-body"})
        if len(data) != amount:
            return await reply(400, {"error": "incomplete-body"})
        body = bytes(data)
        if config.auth == "hmac-sha256" and not hmac.compare_digest(
                supplied.lower(), hmac.new(token, body, sha256).hexdigest()):
            return await reply(401, {"error": "not-authenticated"})
        try:
            receipt, duplicate = await asyncio.to_thread(inbox.append, route, deliveries[0] if deliveries else None, body)
        except DeliveryConflict:
            return await reply(409, {"error": "delivery-conflict"})
        except (WebhookError, OSError, sqlite3.Error):
            return await reply(503, {"error": "inbox-unavailable"})
        return await reply(200 if duplicate else 202, {"receipt": receipt, "duplicate": duplicate})

    return receive_webhook


def main(argv=None):
    cli = argparse.ArgumentParser(prog="commander-webhooks")
    cli.add_argument("--bind", default="127.0.0.1")
    cli.add_argument("--port", type=int, default=8783)
    args = cli.parse_args(argv)
    try:
        with Receiver((args.bind, args.port), load_settings(allow_empty=True),
                      reload_settings=lambda: load_settings(allow_empty=True)) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, WebhookError, sqlite3.Error):
        cli.exit(1, "Thelyn webhook listener unavailable. Check configuration and inbox permissions.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
