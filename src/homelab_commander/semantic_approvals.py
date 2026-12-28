"""Durable semantic approval continuation for the CE action-policy adapter.

Separate from the legacy grant/queue draft. Only trusted runtime identities
may call these methods; no new public tool or live configuration is exposed.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time

from .approvals import MAX_TTL_SECONDS, params_digest
from .policy_runtime import Actor, ConsumedApproval, Request, Role, Scope


class ContinuationError(ValueError):
    """Pending approval unavailable or not valid for this actor."""


@dataclass(frozen=True)
class Continuation:
    job_id: str
    receipt: ConsumedApproval
    parameters: dict


def _request_data(request: Request) -> dict:
    return {"actor": {"identity": request.actor.identity, "role": request.actor.role.value},
            "scope": request.scope.value, "operation_id": request.operation_id,
            "target": request.target, "argument_digest": request.argument_digest,
            "actions": list(request.actions)}


def _request(value: str) -> Request:
    data = json.loads(value)
    actor = data["actor"]
    return Request(Actor(actor["identity"], Role(actor["role"])), Scope(data["scope"]),
                   data["operation_id"], data["target"], data["argument_digest"],
                   tuple(data["actions"]))


def _encode(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


class SemanticApprovalQueue:
    def __init__(self, path: Path | str, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        # Pending arguments must live in private platform state.
        # The platform owns this new queue file; no migration of user files.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o077):
                    raise ContinuationError("private approval state required")
            finally:
                os.close(fd)
        except OSError as exc:
            raise ContinuationError("approval queue unavailable") from exc
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS semantic_requests (
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, request TEXT NOT NULL,
                    arguments TEXT NOT NULL, expires INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                        ('waiting','approved','denied','expired','started','completed','failed')),
                    operator TEXT
                )
            """)
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS semantic_waiting "
                       "ON semantic_requests(actor,request) WHERE state IN ('waiting','approved')")
            # Evidence ledger only: no pending arguments, actor, target, grant
            # or separate decision state. Each row is an observed transition
            # committed with the original semantic queue mutation.
            db.execute("""
                CREATE TABLE IF NOT EXISTS semantic_transitions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN
                        ('requested','granted','denied','expired')),
                    occurred INTEGER NOT NULL, expires INTEGER NOT NULL,
                    action TEXT,
                    UNIQUE(request_id, kind)
                )
            """)

    @contextmanager
    def _connect(self):
        try:
            with closing(sqlite3.connect(self.path, isolation_level=None, timeout=5)) as db:
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise ContinuationError("approval queue unavailable") from exc

    @staticmethod
    def _action(encoded):
        try:
            value = json.loads(encoded).get("operation_id")
            return value if isinstance(value, str) and value else None
        except (ValueError, TypeError, AttributeError):
            return None

    @staticmethod
    def _transition(db, job_id, kind, now, expires, action):
        db.execute("INSERT INTO semantic_transitions(request_id,kind,occurred,expires,action) "
                   "VALUES(?,?,?,?,?)", (job_id, kind, now, expires, action))

    def _expire(self, db, now):
        # This helper is also called by read paths that previously performed an
        # autocommitted expiry UPDATE. Keep evidence and queue expiry atomic in
        # both those calls and the outer park/decide/claim transactions.
        own = not db.in_transaction
        if own:
            db.execute("BEGIN IMMEDIATE")
        try:
            rows = db.execute("SELECT id,expires,request FROM semantic_requests "
                              "WHERE state IN ('waiting','approved') AND expires<=? ORDER BY rowid",
                              (now,)).fetchall()
            for job_id, expires, request in rows:
                self._transition(db, job_id, "expired", now, expires, self._action(request))
            db.execute("UPDATE semantic_requests SET state='expired',arguments='{}' "
                       "WHERE state IN ('waiting','approved') AND expires<=?", (now,))
            if own:
                db.commit()
        except BaseException:
            if own:
                db.rollback()
            raise

    def park(self, request: Request, parameters: dict) -> str:
        """Park only an already admitted, validated request with policy ASK."""
        if request.scope is not Scope.CONNECTED_SYSTEM or not request.actions:
            raise ContinuationError("not a connected-system approval request")
        if params_digest(parameters) != request.argument_digest:
            raise ContinuationError("request arguments do not match")
        encoded = _encode(_request_data(request))
        arguments = _encode(parameters)
        now = int(self.clock())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            current = db.execute("SELECT id FROM semantic_requests WHERE actor=? AND request=? "
                                 "AND state IN ('waiting','approved')",
                                 (request.actor.identity, encoded)).fetchone()
            if current is not None:
                db.commit()
                return current[0]
            job_id = secrets.token_hex(16)
            expires = now + MAX_TTL_SECONDS
            db.execute("INSERT INTO semantic_requests VALUES(?,?,?,?,?,'waiting',NULL)",
                       (job_id, request.actor.identity, encoded, arguments, expires))
            self._transition(db, job_id, "requested", now, expires, request.operation_id)
            db.commit()
            return job_id

    @staticmethod
    def _operator(actor: Actor):
        if actor.role is not Role.OPERATOR:
            raise ContinuationError("operator decision required")

    def decide(self, operator: Actor, job_id: str, *, approve: bool) -> bool:
        self._operator(operator)
        if type(approve) is not bool:
            raise ContinuationError("explicit operator decision required")
        now = int(self.clock())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            row = db.execute("SELECT actor,state,expires,request FROM semantic_requests WHERE id=?",
                             (job_id,)).fetchone()
            if row is None or row[1] != "waiting":
                db.commit()
                return False
            if approve and row[0] == operator.identity:
                raise ContinuationError("self approval is not permitted")
            db.execute("UPDATE semantic_requests SET state=?,operator=?,"
                       "arguments=CASE WHEN ? THEN arguments ELSE '{}' END WHERE id=?",
                       ("approved" if approve else "denied", operator.identity, approve, job_id))
            self._transition(db, job_id, "granted" if approve else "denied", now, row[2], self._action(row[3]))
            db.commit()
            return True

    def waiting(self, operator: Actor) -> list[dict]:
        """Operator list excludes raw request arguments; detailed UI is separate."""
        self._operator(operator)
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            rows = db.execute("SELECT id,request,expires,state FROM semantic_requests "
                              "WHERE state IN ('waiting','approved') ORDER BY rowid").fetchall()
        return [{"job_id": row[0], **json.loads(row[1]), "expires_at": row[2],
                 "state": row[3]} for row in rows]

    def history(self, operator: Actor) -> list[dict]:
        """Existing queue states for operator display, without stored arguments."""
        self._operator(operator)
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            rows = db.execute("SELECT id,request,expires,state FROM semantic_requests ORDER BY rowid DESC").fetchall()
        return [{"job_id": row[0], **json.loads(row[1]), "expires_at": row[2],
                 "state": row[3]} for row in rows]

    def approved_for(self, actor: Actor) -> list[str]:
        """Trusted continuation worker: only this current authenticated actor."""
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            rows = db.execute("SELECT id,request FROM semantic_requests WHERE actor=? "
                              "AND state='approved' ORDER BY rowid", (actor.identity,)).fetchall()
        return [row[0] for row in rows if _request(row[1]).actor == actor]

    def details(self, operator: Actor, job_id: str) -> dict | None:
        """Original pending request arguments for the authenticated operator only.

        The operator's approval page may redact sensitive field values.
        Never include these details in notifications or ordinary audit output.
        """
        self._operator(operator)
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            row = db.execute("SELECT arguments FROM semantic_requests WHERE id=? "
                             "AND state IN ('waiting','approved')", (job_id,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def pending_file_content(self, operator: Actor, job_id: str) -> str | None:
        """Only explicit operator review of an existing pending file-write request."""
        self._operator(operator)
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            row = db.execute("SELECT request,arguments FROM semantic_requests WHERE id=? "
                             "AND state='waiting'", (job_id,)).fetchone()
        if row is None:
            return None
        request = json.loads(row[0])
        if request.get("operation_id") != "host-agent.file_write":
            return None
        params = json.loads(row[1])
        if not isinstance(params, dict):
            return None
        raw = params.get("content_base64")
        return raw if isinstance(raw, str) else None

    def claim(self, actor: Actor, job_id: str) -> Continuation | None:
        """Atomically consume approval; only the original authenticated actor.

        A crash after claim leaves started/unknown; never replay an operation
        whose effect may have occurred. Arguments are removed durably at claim.
        """
        now = int(self.clock())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            row = db.execute("SELECT request,arguments,expires,operator FROM semantic_requests "
                             "WHERE id=? AND actor=? AND state='approved'",
                             (job_id, actor.identity)).fetchone()
            if row is None:
                db.commit()
                return None
            request = _request(row[0])
            parameters = json.loads(row[1])
            if request.actor != actor or params_digest(parameters) != request.argument_digest:
                raise ContinuationError("stored request no longer matches")
            operator = Actor(row[3], Role.OPERATOR)
            receipt = ConsumedApproval(request, operator, row[2])
            if not receipt.covers(request, now):
                raise ContinuationError("approval receipt invalid")
            db.execute("UPDATE semantic_requests SET state='started',arguments='{}' WHERE id=?",
                       (job_id,))
            db.commit()
            return Continuation(job_id, receipt, parameters)

    def finish(self, actor: Actor, job_id: str, *, success: bool):
        with self._connect() as db:
            db.execute("UPDATE semantic_requests SET state=? WHERE id=? AND actor=? AND state='started'",
                       ("completed" if success else "failed", job_id, actor.identity))

    def status(self, actor: Actor, job_id: str) -> dict | None:
        with self._connect() as db:
            self._expire(db, int(self.clock()))
            row = db.execute("SELECT actor,request,state FROM semantic_requests WHERE id=?",
                             (job_id,)).fetchone()
        if row is None:
            return None
        original = _request(row[1])
        if actor.role is not Role.OPERATOR and original.actor != actor:
            return None
        return {"job_id": job_id, "operation": original.operation_id,
                "target": original.target, "state": row[2]}
