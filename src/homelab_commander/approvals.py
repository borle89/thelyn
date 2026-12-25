"""Bound one-time approvals for actions that require consent: storage and issuing.

A grant authorizes exactly one call: one principal, one action (tool name), one approval
class and one canonical parameter set, until an expiry time. Everything else fails closed.

This module is the *approval service side* (see docs/WEB-OPERATIONS.md). Its state lives in two
private directories owned by the approval service's own OS user:

  state dir   grants.json  (issued by the operator CLI only), ledger (consumed grant ids,
              hash-chained), service.lock
  anchor dir  anchor.json  (monotonic consumption counter + chain tip), a *different*
              directory that the operator keeps out of ledger backups/restores

The MCP server process never opens any of these files; it talks to the service through
`approval_service` (Unix socket, peer-uid checked). Consumption order: announce the consumption in
the anchor as `pending` (fsync) -> append to the ledger (fsync) -> commit the anchor (fsync) -> answer
"consumed". From the announcement on the grant counts as consumed even if ledger append or commit are
missing (crash, ledger restored to the last committed state); the next `consume` completes it. If the
announcement itself fails the grant stays usable, but a failure after its atomic rename can already
leave a pending record. At most once, never at least once. An anchor ahead of, or inconsistent with,
the ledger (or of another epoch) means rollback/tampering and blocks every approval until the operator
recovers.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from typing import Any, Callable

# Known approval classes. A tool or grant naming anything else is rejected.
KNOWN_CLASSES = frozenset({"write", "destructive"})
MAX_TTL_SECONDS = 24 * 3600
MAX_FILE_BYTES = 256 * 1024
MAX_GRANTS = 512
GRANT_ID_RE = re.compile(r"[0-9a-f]{32}")
PRINCIPAL_RE = re.compile(r"[A-Za-z0-9._:@-]{1,64}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
LEDGER_HEADER = "homelab-commander-approval-ledger v1"
GRANTS_NAME, LEDGER_NAME, ANCHOR_NAME, LOCK_NAME = "grants.json", "ledger", "anchor.json", "service.lock"
_GRANT_KEYS = {"id", "principal", "action", "class", "params_sha256", "issued_at", "expires_at"}


class ApprovalError(Exception):
    """Approval storage is invalid or unusable (no detail on purpose); callers deny."""


@dataclass(frozen=True)
class Grant:
    id: str
    principal: str
    action: str
    approval_class: str
    params_sha256: str
    issued_at: int
    expires_at: int


def params_digest(args: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of the arguments (sorted keys, no whitespace,
    ASCII). Non-finite numbers and non-JSON types are rejected."""
    try:
        data = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ApprovalError("parameters not canonicalizable") from None
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _parse_grant(e: Any) -> Grant:
    if not isinstance(e, dict) or set(e) != _GRANT_KEYS:
        raise ApprovalError("invalid grant")
    if not (
        isinstance(e["id"], str) and GRANT_ID_RE.fullmatch(e["id"])
        and isinstance(e["principal"], str) and PRINCIPAL_RE.fullmatch(e["principal"])
        and isinstance(e["action"], str) and e["action"]
        and isinstance(e["class"], str) and e["class"] in KNOWN_CLASSES
        and isinstance(e["params_sha256"], str) and DIGEST_RE.fullmatch(e["params_sha256"])
        and _is_int(e["issued_at"]) and _is_int(e["expires_at"])
    ):
        raise ApprovalError("invalid grant")
    if not 0 < e["expires_at"] - e["issued_at"] <= MAX_TTL_SECONDS:
        raise ApprovalError("invalid grant lifetime")
    return Grant(e["id"], e["principal"], e["action"], e["class"], e["params_sha256"], e["issued_at"], e["expires_at"])


# --- private file helpers -----------------------------------------------------------


def _check_private_dir(path: str) -> None:
    try:
        st = os.stat(path)
    except OSError:
        raise ApprovalError("state directory unusable") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise ApprovalError("state directory must be private (0700, owned by the service user)")


def _open_private(path: str, flags: int) -> tuple[int, os.stat_result]:
    """Open a regular, service-owned, owner-only file without following symlinks."""
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise ApprovalError("file unusable") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.geteuid() or st.st_size > MAX_FILE_BYTES:
            raise ApprovalError("file unusable")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _fsync_dir(path: str) -> None:
    dfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _write_new(path: str, data: bytes) -> None:
    """Create a new 0600 file exclusively, fsynced, plus its directory entry."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(os.path.dirname(os.path.abspath(path)))


def _replace_atomic(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp.{secrets.token_hex(4)}"
    try:
        _write_new(tmp, data)
        os.replace(tmp, path)
        _fsync_dir(os.path.dirname(os.path.abspath(path)))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


EPOCH_RE = re.compile(r"[0-9a-f]{32}")


def _new_epoch() -> str:
    return secrets.token_hex(16)


def _grants_doc(epoch: str, grants: list[Grant]) -> bytes:
    doc = {
        "version": 1,
        "epoch": epoch,
        "grants": [
            {"id": g.id, "principal": g.principal, "action": g.action, "class": g.approval_class,
             "params_sha256": g.params_sha256, "issued_at": g.issued_at, "expires_at": g.expires_at}
            for g in grants
        ],
    }
    return (json.dumps(doc, sort_keys=True) + "\n").encode("ascii")


def load_grants_doc(path: str) -> tuple[str, list[Grant]]:
    """Read and strictly validate the grants file; returns (epoch, grants). Any defect rejects
    the whole file."""
    fd, _ = _open_private(path, os.O_RDONLY)
    try:
        raw = os.read(fd, MAX_FILE_BYTES + 1)
    except OSError:
        raise ApprovalError("grants unreadable") from None
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise ApprovalError("grants file too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ApprovalError("grants unparsable") from None
    if (
        not isinstance(data, dict) or set(data) != {"version", "epoch", "grants"} or data["version"] != 1
        or not isinstance(data["epoch"], str) or not EPOCH_RE.fullmatch(data["epoch"]) or not isinstance(data["grants"], list)
    ):
        raise ApprovalError("grants file invalid")
    if len(data["grants"]) > MAX_GRANTS:
        raise ApprovalError("too many grants")
    grants = [_parse_grant(g) for g in data["grants"]]
    if len({g.id for g in grants}) != len(grants):
        raise ApprovalError("duplicate grant id")
    return data["epoch"], grants


def load_grants(path: str, epoch: str | None = None) -> list[Grant]:
    """Grants of the current epoch; with `epoch` given, a grants file of another epoch (restored
    from before a recovery) is rejected."""
    file_epoch, grants = load_grants_doc(path)
    if epoch is not None and file_epoch != epoch:
        raise ApprovalError("grants epoch mismatch")
    return grants


# --- ledger + anchor ----------------------------------------------------------------


def _header(epoch: str) -> bytes:
    return f"{LEDGER_HEADER} epoch={epoch}\n".encode("ascii")


def _chain0(epoch: str) -> str:
    return hashlib.sha256(_header(epoch)[:-1]).hexdigest()


def _parse_ledger(raw: bytes) -> tuple[str, list[str], list[str]]:
    """Verify header and hash chain; return (epoch, entry ids in order, chain value after each
    entry). Garbage, an unterminated last line (crash mid-write) or a broken chain fail closed."""
    if len(raw) > MAX_FILE_BYTES:
        raise ApprovalError("ledger too large")
    nl = raw.find(b"\n")
    first = raw[:nl].decode("ascii", "replace") if nl >= 0 else ""
    prefix = LEDGER_HEADER + " epoch="
    if nl < 0 or not first.startswith(prefix) or not EPOCH_RE.fullmatch(first[len(prefix):]):
        raise ApprovalError("ledger missing or not initialized")
    if not raw.endswith(b"\n"):
        raise ApprovalError("ledger damaged")
    epoch = first[len(prefix):]
    try:
        lines = raw[nl + 1:].decode("ascii").split("\n")[:-1]
    except UnicodeDecodeError:
        raise ApprovalError("ledger damaged") from None
    chain, order, chains = _chain0(epoch), [], []
    for line in lines:
        parts = line.split(" ")
        chain = hashlib.sha256((chain + parts[0]).encode("ascii")).hexdigest()
        if len(parts) != 2 or not GRANT_ID_RE.fullmatch(parts[0]) or parts[1] != chain:
            raise ApprovalError("ledger damaged")
        order.append(parts[0])
        chains.append(chain)
    if len(set(order)) != len(order):
        raise ApprovalError("ledger damaged")
    return epoch, order, chains


@dataclass(frozen=True)
class Anchor:
    epoch: str
    count: int
    tip: str
    pending: tuple[str, str] | None = None  # (grant id, chain after it): consumption announced before the ledger append


def _anchor_doc(a: Anchor) -> bytes:
    return (json.dumps(_anchor_obj(a), sort_keys=True) + "\n").encode("ascii")


def _anchor_obj(a: Anchor) -> dict[str, Any]:
    return {"version": 1, "epoch": a.epoch, "count": a.count, "tip": a.tip,
            "pending": None if a.pending is None else {"id": a.pending[0], "chain": a.pending[1]}}


def anchor_from_obj(d: Any) -> Anchor:
    """Strictly validate one anchor record (file or witness answer); any defect is an error."""
    try:
        if (
            not isinstance(d, dict) or set(d) != {"version", "epoch", "count", "tip", "pending"} or d["version"] != 1
            or not isinstance(d["epoch"], str) or not EPOCH_RE.fullmatch(d["epoch"])
            or not _is_int(d["count"]) or d["count"] < 0
            or not isinstance(d["tip"], str) or not DIGEST_RE.fullmatch(d["tip"])
        ):
            raise ValueError
        p = d["pending"]
        pending = None
        if p is not None:
            if not isinstance(p, dict) or set(p) != {"id", "chain"} or not isinstance(p["id"], str) or not GRANT_ID_RE.fullmatch(p["id"]) \
                    or not isinstance(p["chain"], str) or not DIGEST_RE.fullmatch(p["chain"]):
                raise ValueError
            pending = (p["id"], p["chain"])
        return Anchor(d["epoch"], d["count"], d["tip"], pending)
    except (ValueError, RecursionError):
        raise ApprovalError("anchor invalid") from None


def _read_anchor(path: str) -> Anchor:
    fd, _ = _open_private(path, os.O_RDONLY)
    try:
        raw = os.read(fd, 4096)
    except OSError:
        raise ApprovalError("anchor unreadable") from None
    finally:
        os.close(fd)
    try:
        return anchor_from_obj(json.loads(raw.decode("ascii")))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ApprovalError("anchor invalid") from None


def fresh_anchor(epoch: str) -> Anchor:
    return Anchor(epoch, 0, _chain0(epoch))


def valid_transition(old: Anchor, new: Anchor) -> bool:
    """The only anchor moves the consumption protocol ever makes: announce (pending set, count/tip
    unchanged, chain = H(tip + id)) and commit (count + 1, tip = announced chain, pending cleared).
    Same epoch always; identical re-sends are idempotent; everything else, in particular any
    decrease or a changed epoch, is refused. Enforced by an independent witness."""
    if new.epoch != old.epoch:
        return False
    if new == old:
        return True
    if new.count == old.count:
        if old.pending is None and new.pending is not None and new.tip == old.tip:
            return new.pending[1] == hashlib.sha256((old.tip + new.pending[0]).encode("ascii")).hexdigest()
        return False
    return new.count == old.count + 1 and old.pending is not None and new.pending is None and new.tip == old.pending[1]


class AnchorBackend:
    """Where the rollback anchor lives. `read`/`write` must be durable before returning and fail with
    ApprovalError (never a guess) when the anchor is missing, unreachable or invalid."""

    strict_length = False  # True: a ledger longer than the committed anchor (no pending) is inconsistent

    def read(self) -> Anchor:
        raise NotImplementedError

    def write(self, anchor: Anchor) -> None:
        raise NotImplementedError

    def fresh_epoch(self) -> str:
        """Epoch for a new ledger (init/recover)."""
        raise NotImplementedError

    def install_fresh(self, epoch: str) -> None:
        raise NotImplementedError

    def retire(self, suffix: str) -> None:
        raise NotImplementedError


class FileAnchorBackend(AnchorBackend):
    """Anchor file in a second private directory of the SAME service user. Detects a rollback of the
    ledger alone. It does NOT survive a joint restore of ledger and anchor (same user, same host,
    typically same backup) and the service user can rewrite it: development/test grade only."""

    def __init__(self, anchor_dir: str) -> None:
        if not anchor_dir or "\0" in anchor_dir:
            raise ApprovalError("approval paths required")
        _check_private_dir(anchor_dir)
        self.dir = anchor_dir
        self.path = os.path.join(anchor_dir, ANCHOR_NAME)

    def read(self) -> Anchor:
        return _read_anchor(self.path)

    def write(self, anchor: Anchor) -> None:
        try:
            _replace_atomic(self.path, _anchor_doc(anchor))
        except OSError:
            raise ApprovalError("anchor write failed") from None

    def fresh_epoch(self) -> str:
        return _new_epoch()

    def install_fresh(self, epoch: str) -> None:
        _write_new(self.path, _anchor_doc(fresh_anchor(epoch)))

    def retire(self, suffix: str) -> None:
        if os.path.lexists(self.path):
            os.rename(self.path, self.path + suffix)
            _fsync_dir(self.dir)


def as_backend(anchor: "str | AnchorBackend", state_dir: str) -> AnchorBackend:
    """A string is an anchor directory (file backend); it must differ from the state directory."""
    if isinstance(anchor, AnchorBackend):
        return anchor
    if not state_dir or "\0" in state_dir + str(anchor):
        raise ApprovalError("approval paths required")
    if os.path.realpath(state_dir) == os.path.realpath(anchor):
        raise ApprovalError("anchor must live in a different directory than the ledger")
    return FileAnchorBackend(anchor)


def _verify(epoch: str, order: list[str], chains: list[str], anchor: Anchor, strict_length: bool = False) -> set[str]:
    """Ledger vs. anchor. Returns the set of consumed ids (including an announced, pending one).
    Same epoch; ledger at least as long as the anchor has seen, unchanged; a pending consumption
    is burned whether or not its ledger entry exists (crash/restore window)."""
    if epoch != anchor.epoch:
        raise ApprovalError("ledger epoch mismatch")
    if anchor.count > len(chains):
        raise ApprovalError("ledger rolled back")
    if anchor.tip != (_chain0(epoch) if anchor.count == 0 else chains[anchor.count - 1]):
        raise ApprovalError("ledger inconsistent with anchor")
    if strict_length and anchor.pending is None and len(chains) != anchor.count:
        # With an independent witness every ledger entry is committed there before the next call:
        # a longer ledger without a pending announcement means the witness is older than the ledger.
        raise ApprovalError("anchor older than ledger")
    ids = set(order)
    if anchor.pending is not None:
        pid, pchain = anchor.pending
        if len(chains) == anchor.count + 1:
            if order[anchor.count] != pid or chains[anchor.count] != pchain:
                raise ApprovalError("ledger inconsistent with anchor")
        elif len(chains) != anchor.count:
            raise ApprovalError("ledger inconsistent with anchor")
        ids.add(pid)
    return ids


class ApprovalStore:
    """Service-side view of grants, ledger and anchor. Grants are re-read on every lookup so the
    operator can issue without restarting; any defect denies every approval."""

    def __init__(self, state_dir: str, anchor: "str | AnchorBackend", clock: Callable[[], float] = time.time) -> None:
        self.anchor = as_backend(anchor, state_dir)
        _check_private_dir(state_dir)
        self.grants_path = os.path.join(state_dir, GRANTS_NAME)
        self.ledger_path = os.path.join(state_dir, LEDGER_NAME)
        self.clock = clock
        # Never created here: missing/rolled-back/inconsistent state must be seen, not healed.
        fd, _ = self._open_ledger()
        try:
            self._state(fd)
        finally:
            os.close(fd)

    def _open_ledger(self) -> tuple[int, os.stat_result]:
        # O_APPEND so that it also works on an append-only (`chattr +a`) inode.
        return _open_private(self.ledger_path, os.O_RDWR | os.O_APPEND)

    def _state(self, fd: int) -> tuple[str, list[str], list[str], Anchor, set[str]]:
        try:
            raw = os.pread(fd, MAX_FILE_BYTES + 1, 0)
        except OSError:
            raise ApprovalError("ledger unreadable") from None
        epoch, order, chains = _parse_ledger(raw)
        anchor = self.anchor.read()
        return epoch, order, chains, anchor, _verify(epoch, order, chains, anchor, self.anchor.strict_length)

    def find(self, principal: str | None, action: str, approval_class: str, args: dict[str, Any]) -> Grant | None:
        return self.find_by_digest(principal, action, approval_class, params_digest(args))

    def find_by_digest(self, principal: str | None, action: str, approval_class: str, digest: str) -> Grant | None:
        """Return a matching, unexpired, unconsumed grant, else None. Raises ApprovalError if
        grants, ledger or anchor are unusable. Never reveals *why* nothing matched."""
        if not principal or not isinstance(principal, str) or approval_class not in KNOWN_CLASSES:
            return None
        now = self.clock()
        fd, _ = self._open_ledger()
        try:
            epoch, _, _, _, ids = self._state(fd)
        finally:
            os.close(fd)
        for g in load_grants(self.grants_path, epoch):
            if (
                g.principal == principal and g.action == action and g.approval_class == approval_class
                and g.params_sha256 == digest and g.issued_at <= now < g.expires_at and g.id not in ids
            ):
                return g
        return None

    def _append(self, fd: int, grant_id: str, chain: str) -> None:
        data = f"{grant_id} {chain}\n".encode("ascii")
        try:
            if os.write(fd, data) != len(data):
                raise ApprovalError("short ledger write")
            os.fsync(fd)
        except OSError:
            raise ApprovalError("ledger write failed") from None

    def _put_anchor(self, a: Anchor) -> None:
        self.anchor.write(a)

    def consume(self, grant: Grant) -> bool:
        """Atomically mark the grant consumed. True for exactly one caller.

        One exclusive flock on the ledger covers the whole sequence across threads and processes
        (each call has its own open file description):
          1. verify ledger/anchor; finish a consumption left half-done by a crash;
          2. grant must still be in the current grants file (current epoch) and valid;
          3. announce the consumption in the anchor (pending; fsync)  <- from here the grant is burned
          4. append to the ledger (fsync); 5. commit the anchor (fsync).
        True is returned only after 5. False: already consumed, expired, or no longer granted
        (operator invalidation). ApprovalError: state defective or a write failed; the caller must
        not run the action (after step 3 the grant stays burned even if 4/5 failed).
        """
        fd, _ = self._open_ledger()
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                raise ApprovalError("ledger lock failed") from None
            epoch, order, chains, anchor, ids = self._state(fd)
            if anchor.pending is not None:  # finish the earlier consumption first (never skip it)
                pid, pchain = anchor.pending
                if len(chains) == anchor.count:
                    self._append(fd, pid, pchain)
                    order, chains = order + [pid], chains + [pchain]
                anchor = Anchor(epoch, len(chains), chains[-1], None)
                self._put_anchor(anchor)
            if grant.id in ids:
                return False
            if grant not in load_grants(self.grants_path, epoch):  # re-validated against the *current* file
                return False
            if not grant.issued_at <= self.clock() < grant.expires_at:
                return False
            tip = chains[-1] if chains else _chain0(epoch)
            chain = hashlib.sha256((tip + grant.id).encode("ascii")).hexdigest()
            self._put_anchor(Anchor(epoch, len(chains), tip, (grant.id, chain)))
            self._append(fd, grant.id, chain)
            self._put_anchor(Anchor(epoch, len(chains) + 1, chain, None))
            return True
        finally:
            os.close(fd)  # also releases the flock


# --- operator side (runs as the approval service user; not reachable via MCP) --------


def _write_fresh_state(state_dir: str, anchor: AnchorBackend, epoch: str) -> None:
    _write_new(os.path.join(state_dir, LEDGER_NAME), _header(epoch))
    anchor.install_fresh(epoch)


def init_state(state_dir: str, anchor: "str | AnchorBackend") -> None:
    """Fresh deployment: create empty grants, ledger and anchor under a new random epoch.
    Refuses to touch existing files."""
    _check_private_dir(state_dir)
    anchor = as_backend(anchor, state_dir)
    epoch = anchor.fresh_epoch()
    try:
        _write_new(os.path.join(state_dir, GRANTS_NAME), _grants_doc(epoch, []))
        _write_fresh_state(state_dir, anchor, epoch)
    except OSError:
        raise ApprovalError("init failed") from None


class _Flock:
    def __init__(self, path: str, blocking: bool) -> None:
        self.path, self.blocking, self.fd = path, blocking, -1

    def __enter__(self) -> "_Flock":
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except OSError:
            if self.fd >= 0:
                os.close(self.fd)
            raise ApprovalError("lock held or unusable") from None
        return self

    def __exit__(self, *exc: object) -> None:
        os.close(self.fd)


def ServiceLock(state_dir: str) -> _Flock:
    """Held for the whole lifetime of the approval service; `recover` needs it too (non-blocking),
    so recovery is refused while a service instance runs."""
    return _Flock(os.path.join(state_dir, LOCK_NAME), blocking=False)


def _issue_lock(state_dir: str) -> _Flock:
    """Serializes grant-file mutations: `issue` and `recover` both take it (blocking)."""
    return _Flock(os.path.join(state_dir, LOCK_NAME + ".issue"), blocking=True)


def recover(state_dir: str, anchor: "str | AnchorBackend", now: float | None = None) -> str:
    """Controlled operator reset after rollback/loss/damage. Needs the service lock (no running
    service) and the issue lock, starts a NEW random epoch that old ledger/grants copies cannot
    satisfy, invalidates ALL outstanding grants, retires old ledger/anchor under a timestamp and
    creates fresh ones. Returns the retirement suffix. Never automatic."""
    _check_private_dir(state_dir)
    anchor = as_backend(anchor, state_dir)
    suffix = f".retired-{int(time.time() if now is None else now)}-{secrets.token_hex(3)}"
    epoch = anchor.fresh_epoch()  # witness backend: only a freshly reset witness yields an epoch
    with ServiceLock(state_dir), _issue_lock(state_dir):
        try:
            _replace_atomic(os.path.join(state_dir, GRANTS_NAME), _grants_doc(epoch, []))  # (1) invalidate first
            p = os.path.join(state_dir, LEDGER_NAME)
            if os.path.lexists(p):
                os.rename(p, p + suffix)
                _fsync_dir(state_dir)
            anchor.retire(suffix)
            _write_fresh_state(state_dir, anchor, epoch)
        except OSError:
            raise ApprovalError("recover failed") from None
    return suffix


def issue_grant(
    state_dir: str,
    anchor: "str | AnchorBackend",
    *,
    principal: str,
    action: str,
    approval_class: str,
    args: dict[str, Any],
    ttl_seconds: int,
    now: float | None = None,
) -> Grant:
    """Append one grant to the grants file and return it. Expired grants are dropped on the way.
    Serialized with `recover` by the issue lock; the file is replaced atomically. Refused if the
    grants file is of another epoch than the anchor."""
    if not PRINCIPAL_RE.fullmatch(principal or "") or not action or approval_class not in KNOWN_CLASSES:
        raise ApprovalError("invalid grant request")
    if not _is_int(ttl_seconds) or not 0 < ttl_seconds <= MAX_TTL_SECONDS:
        raise ApprovalError("invalid ttl")
    _check_private_dir(state_dir)
    anchor = as_backend(anchor, state_dir)
    t = int(math.floor(time.time() if now is None else now))
    grant = Grant(secrets.token_hex(16), principal, action, approval_class, params_digest(args), t, t + ttl_seconds)
    path = os.path.join(state_dir, GRANTS_NAME)
    with _issue_lock(state_dir):
        try:
            epoch, existing = load_grants_doc(path)  # a defective file is never overwritten silently
            if epoch != anchor.read().epoch:
                raise ApprovalError("grants epoch mismatch")
            entries = [g for g in existing if g.expires_at > t] + [grant]
            if len(entries) > MAX_GRANTS:
                raise ApprovalError("too many grants")
            _replace_atomic(path, _grants_doc(epoch, entries))
        except OSError:
            raise ApprovalError("issue failed") from None
    return grant


def add_anchor_args(p: Any) -> None:
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--witness-socket", help="independent anchor witness (docs/WEB-OPERATIONS.md); the production setting")
    g.add_argument("--anchor-dir", help="file anchor in a second directory; needs --allow-file-anchor")
    p.add_argument("--allow-file-anchor", action="store_true",
                   help="acknowledge that the file anchor does NOT detect a joint restore of ledger and anchor (dev/test only)")


def backend_from_args(ns: Any) -> AnchorBackend:
    """Fail closed: without an explicit witness the file anchor must be consciously allowed."""
    if ns.witness_socket:
        from .anchor_witness import WitnessAnchorBackend

        return WitnessAnchorBackend(ns.witness_socket)
    if not ns.allow_file_anchor:
        raise ApprovalError("file anchor not allowed without --allow-file-anchor")
    return as_backend(ns.anchor_dir, ns.state_dir)


def main(argv: list[str] | None = None) -> int:
    """Operator CLI (`homelab-commander-approve`), run as the approval service user:
    init | issue (parameters as a JSON object on stdin; prints the grant id) | recover."""
    import argparse
    import sys

    p = argparse.ArgumentParser(prog="homelab-commander-approve", description="Operator tool for bound one-time approvals.")
    p.add_argument("--state-dir", required=True)
    add_anchor_args(p)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="fresh deployment only")
    sub.add_parser("recover", help="controlled reset; refused while the service runs; invalidates all grants")
    i = sub.add_parser("issue")
    i.add_argument("--principal", required=True)
    i.add_argument("--action", required=True)
    i.add_argument("--class", dest="approval_class", required=True, choices=sorted(KNOWN_CLASSES))
    i.add_argument("--ttl", type=int, required=True, help=f"seconds, 1..{MAX_TTL_SECONDS}")
    ns = p.parse_args(argv)
    try:
        anchor = backend_from_args(ns)
        if ns.cmd == "init":
            init_state(ns.state_dir, anchor)
        elif ns.cmd == "recover":
            print(recover(ns.state_dir, anchor))
        else:
            args = json.loads(sys.stdin.read(MAX_FILE_BYTES))
            if not isinstance(args, dict):
                raise ValueError
            print(issue_grant(ns.state_dir, anchor, principal=ns.principal, action=ns.action,
                              approval_class=ns.approval_class, args=args, ttl_seconds=ns.ttl).id)
    except (ValueError, RecursionError, ApprovalError):
        print("homelab-commander-approve: refused", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
