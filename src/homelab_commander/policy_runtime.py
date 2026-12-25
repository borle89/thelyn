"""Durable preferences and the server-side policy decision adapter.

Independent of legacy identity/tool admission. Not attached to live request
routing: the caller must provide authenticated identity and validated scope
from the actual dispatcher rather than from external request parameters.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import hashlib
import json
import sqlite3
import time
import uuid

from .action_policy import CATEGORIES
from .action_policy import ACTIONS, ActionPolicy, Decision, classify


class PolicyStateError(ValueError):
    """Policy state is unavailable or has changed; no partial update."""


class Role(str, Enum):
    INTERNAL = "internal"
    OPERATOR = "operator"
    EXTERNAL = "external"


@dataclass(frozen=True)
class Actor:
    """Authenticated runtime identity, constructed by the trusted server only."""
    identity: str
    role: Role

    def __post_init__(self):
        if not isinstance(self.identity, str) or not self.identity or not isinstance(self.role, Role):
            raise ValueError("invalid actor")


class Scope(str, Enum):
    """Provider scope resolved by trusted routing, not submitted by a client."""
    CONNECTED_SYSTEM = "connected_system"
    PLATFORM_READ = "platform_read"
    PLATFORM_WRITE = "platform_write"
    APPROVAL_REQUEST = "approval_request"
    PAUSE_REQUEST = "pause_request"


@dataclass(frozen=True)
class Snapshot:
    revision: int
    policy: ActionPolicy
    pause_until: int | None

    def pause_active(self, now: int) -> bool:
        return self.pause_until is not None and now < self.pause_until


class PolicyStore:
    """A distinct versioned SQLite state document; never opens v1 policy files.

    Construct against platform-managed writable state. No environment
    migration or startup behavior changes are introduced by this module.
    """
    def __init__(self, path: Path | str, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS action_policy_state ("
                       "id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,"
                       "document TEXT NOT NULL, pause_until INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS policy_pause_evidence ("
                       "seq INTEGER PRIMARY KEY AUTOINCREMENT, pause_id TEXT UNIQUE NOT NULL, "
                       "started INTEGER NOT NULL, deadline INTEGER NOT NULL, ended INTEGER)")
            db.execute("INSERT OR IGNORE INTO action_policy_state VALUES (1, 0, ?, NULL)",
                       (self._encode(ActionPolicy()),))

    @contextmanager
    def _connect(self):
        try:
            with closing(sqlite3.connect(self.path, isolation_level=None, timeout=5)) as db:
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise PolicyStateError("action policy state unavailable") from exc

    @staticmethod
    def _encode(policy: ActionPolicy) -> str:
        return json.dumps(policy.to_json(), sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _read(db) -> Snapshot:
        row = db.execute("SELECT revision, document, pause_until "
                         "FROM action_policy_state WHERE id=1").fetchone()
        if row is None:
            raise PolicyStateError("action policy state missing")
        try:
            return Snapshot(row[0], ActionPolicy.from_json(json.loads(row[1])), row[2])
        except (TypeError, ValueError) as exc:
            raise PolicyStateError("invalid stored action policy") from exc

    def snapshot(self) -> Snapshot:
        with self._connect() as db:
            return self._read(db)

    @staticmethod
    def _operator(actor: Actor):
        if actor.role is not Role.OPERATOR:
            raise PermissionError("operator action required")

    def _change(self, actor: Actor, expected_revision: int, transform, *, pause_action=None, pause_now=None) -> Snapshot:
        self._operator(actor)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._read(db)
            if current.revision != expected_revision:
                raise PolicyStateError("action policy state has changed")
            policy, pause_until = transform(current)
            revision = current.revision + 1
            db.execute("UPDATE action_policy_state SET revision=?,document=?,pause_until=? WHERE id=1",
                       (revision, self._encode(policy), pause_until))
            if pause_action is not None:
                db.execute("UPDATE policy_pause_evidence SET ended=min(deadline, ?) WHERE ended IS NULL",
                           (pause_now,))
                if pause_action == "start":
                    db.execute("INSERT INTO policy_pause_evidence(pause_id,started,deadline) VALUES(?,?,?)",
                               (uuid.uuid4().hex, pause_now, pause_until))
            db.commit()
            return Snapshot(revision, policy, pause_until)

    def set_action(self, actor: Actor, expected_revision: int, action: str, *,
                   ask: bool | None = None, forbidden: bool | None = None) -> Snapshot:
        return self._change(actor, expected_revision,
                            lambda s: (s.policy.with_action(action, ask=ask, forbidden=forbidden),
                                       s.pause_until))

    def set_category(self, actor: Actor, expected_revision: int, category: str, *,
                     ask: bool | None = None, forbidden: bool | None = None) -> Snapshot:
        return self._change(actor, expected_revision,
                            lambda s: (s.policy.with_category(category, ask=ask, forbidden=forbidden),
                                       s.pause_until))

    def set_category_preferences(self, actor: Actor, expected_revision: int,
                                 category: str, changes) -> Snapshot:
        """Commit a complete category's edits in one revision-checked transaction."""
        actions = CATEGORIES.get(category)
        if actions is None or set(changes) != set(actions):
            raise ValueError("invalid category preferences")
        def transform(snapshot):
            policy = snapshot.policy
            for action in actions:
                ask, forbidden = changes[action]
                if (ask is not None and type(ask) is not bool) or type(forbidden) is not bool:
                    raise ValueError("invalid approval preference")
                # A prohibition disables ordinary approval; retain its previous
                # preference so lifting the prohibition restores it.
                current = policy.preference(action)
                if ask is None and not forbidden and not current.forbidden:
                    raise ValueError("missing approval preference")
                policy = policy.with_action(action, ask=None if forbidden else ask,
                                            forbidden=forbidden)
            return policy, snapshot.pause_until
        return self._change(actor, expected_revision, transform)

    def reset_preferences(self, actor: Actor, expected_revision: int) -> Snapshot:
        """Restore canonical action defaults without changing admission or active pause."""
        return self._change(actor, expected_revision,
                            lambda s: (ActionPolicy(), s.pause_until))

    def start_pause(self, actor: Actor, expected_revision: int, duration_seconds: int) -> Snapshot:
        # Positive finite duration; no implicit extension. No arbitrary maximum
        # imposed by the policy foundation. SQLite timestamps are signed int64.
        if type(duration_seconds) is not int or duration_seconds <= 0:
            raise ValueError("positive duration required")
        now = int(self.clock())
        until = now + duration_seconds
        if until > 2**63 - 1:
            raise ValueError("duration cannot be represented")
        return self._change(actor, expected_revision, lambda s: (s.policy, until),
                            pause_action="start", pause_now=now)

    def stop_pause(self, actor: Actor, expected_revision: int) -> Snapshot:
        return self._change(actor, expected_revision, lambda s: (s.policy, None),
                            pause_action="stop", pause_now=int(self.clock()))


@dataclass(frozen=True)
class Request:
    """One authorized canonical operation after provider and target resolution."""
    actor: Actor
    scope: Scope
    operation_id: str
    target: str | None
    argument_digest: str
    actions: tuple[str, ...]

    def __post_init__(self):
        if (not isinstance(self.actor, Actor) or not isinstance(self.scope, Scope)
                or not isinstance(self.operation_id, str) or not self.operation_id
                or (self.target is not None and (not isinstance(self.target, str) or not self.target))
                or len(self.argument_digest) != 64
                or any(c not in "0123456789abcdef" for c in self.argument_digest)
                or not isinstance(self.actions, tuple)
                or any(action not in ACTIONS for action in self.actions)):
            raise ValueError("invalid canonical policy request")

    @classmethod
    def from_binding(cls, actor: Actor, scope: Scope, binding, parameters, *,
                     target: str | None):
        # The provider-resolved target is a separate trusted dispatcher value.
        # The digest binds the already validated original arguments, including
        # target if present; never log or return the raw argument data.
        payload = json.dumps(parameters, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode()
        digest = hashlib.sha256(payload).hexdigest()
        actions = classify(binding, parameters) if scope is Scope.CONNECTED_SYSTEM else ()
        return cls(actor, scope, binding.id, target, digest, actions)


@dataclass(frozen=True)
class ConsumedApproval:
    """Receipt of a trusted queue's successful single-use claim/consumption.

    The queue, not this adapter, must validate operator authorization, atomically
    consume the grant and supply the original request's binding. Never
    deserialize this object from public MCP/API arguments.
    """
    request: Request
    approving_operator: Actor
    expires_at: int

    def covers(self, request: Request, now: int) -> bool:
        return (self.approving_operator.role is Role.OPERATOR
                and self.approving_operator.identity != request.actor.identity
                and self.request == request and now < self.expires_at)


class Outcome(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class ResolvedOperation:
    """Trusted dispatcher result: canonical provider scope and logical target."""
    scope: Scope
    target: str | None


class InvocationPolicy:
    """Per-invocation policy context supplied by trusted runtime wiring.

    The resolver is part of the server, not a public request parameter. It
    must use the same validated target/provider resolution as execution.
    No default actor or deployment option is inferred.
    """
    def __init__(self, adapter, actor: Actor, resolve):
        self.adapter = adapter
        self.actor = actor
        self.resolve = resolve

    def request(self, binding, parameters) -> Request:
        resolved = self.resolve(binding, parameters)
        if not isinstance(resolved, ResolvedOperation):
            raise PolicyStateError("canonical provider scope unavailable")
        return Request.from_binding(self.actor, resolved.scope, binding, parameters,
                                    target=resolved.target)

    def evaluate(self, binding, parameters, *, operator_deliberate: bool = False,
                 consumed_approval: ConsumedApproval | None = None) -> Outcome:
        return self.adapter.decide(self.request(binding, parameters),
                                   operator_deliberate=operator_deliberate,
                                   consumed_approval=consumed_approval)


class DecisionAdapter:
    """One shared call boundary. Ordinary v1 authorization happens first."""
    def __init__(self, store: PolicyStore):
        self.store = store

    def decide(self, request: Request, *, operator_deliberate: bool = False,
               consumed_approval: ConsumedApproval | None = None) -> Outcome:
        # Only the trusted authenticated Web handler can set operator_deliberate;
        # passing the flag on an external role never changes the decision.
        if request.scope is Scope.PLATFORM_WRITE and request.actor.role is Role.EXTERNAL:
            return Outcome.DENY
        if request.scope is not Scope.CONNECTED_SYSTEM:
            # Existing authentication and role-specific handler authorization still
            # apply. Approval/pause REQUESTS are the narrow explicit exception.
            return Outcome.ALLOW
        now = int(self.store.clock())
        snapshot = self.store.snapshot()
        result = snapshot.policy.decide(
            request.actions,
            operator_confirmed=operator_deliberate and request.actor.role is Role.OPERATOR,
            approval_pause=snapshot.pause_active(now),
            one_off_approved=consumed_approval is not None and consumed_approval.covers(request, now),
        )
        return {Decision.WITHOUT_ASKING: Outcome.ALLOW, Decision.ASK_FIRST: Outcome.ASK,
                Decision.FORBIDDEN: Outcome.DENY}[result]
