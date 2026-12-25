"""Audit sinks. Records are fixed-vocabulary dicts; sinks never see client content.

A sink either persists a record or raises AuditError. Callers must treat
AuditError as "this event is not recorded". The file sink gives a durable
append (write + fsync); it is neither tamper-proof nor transactional.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import time
from typing import IO, Any, Protocol

SCHEMA_VERSION = 1
# Identities come from the operator's environment, but are still not written
# freely: anything outside this pattern is replaced by a placeholder.
IDENTITY_RE = re.compile(r"[A-Za-z0-9._:@-]{1,64}")
AUDIT_BAD_IDENTITY = "<invalid-identity>"
MAX_RECORD_BYTES = 1024


class AuditError(Exception):
    """The audit record could not be persisted (no detail on purpose)."""


class AuditConfigError(ValueError):
    """Audit configuration is invalid; the server must refuse to start."""


class Sink(Protocol):
    def emit(self, record: dict[str, Any]) -> None: ...

    def close(self) -> None: ...


def safe_identity(identity: str | None) -> str | None:
    if identity is None:
        return None
    return identity if IDENTITY_RE.fullmatch(identity) else AUDIT_BAD_IDENTITY


class _Base:
    def __init__(self) -> None:
        self.run = secrets.token_hex(8)  # distinguishes process restarts in one file
        self._seq = 0

    def _encode(self, record: dict[str, Any]) -> bytes:
        self._seq += 1
        full = {
            "v": SCHEMA_VERSION,
            "run": self.run,
            "seq": self._seq,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **record,
        }
        data = (json.dumps(full, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")
        if len(data) > MAX_RECORD_BYTES:  # fixed vocabulary should never get here
            raise AuditError("record too large")
        return data


class FileSink(_Base):
    """Durable append-only JSON-lines file (O_APPEND, mode 0600, fsync per record)."""

    def __init__(self, path: str) -> None:
        super().__init__()
        if not path or "\0" in path:
            raise AuditConfigError("invalid audit path")
        base = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK  # NONBLOCK: a FIFO must not hang
        created = False
        try:
            try:
                fd = os.open(path, base | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
            except FileExistsError:
                fd = os.open(path, base)
        except OSError as exc:
            raise AuditConfigError(f"audit file unusable: {type(exc).__name__}") from None
        dirty = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise AuditConfigError("audit path is not a regular file")
            if st.st_mode & 0o077:
                raise AuditConfigError("audit file must not be accessible to group/others")
            if st.st_uid != os.geteuid():
                raise AuditConfigError("audit file must be owned by the server user")
            # Always, not only on creation: a crash or fsync failure after O_CREAT leaves the
            # file behind, and a restart must not accept it with an unsynced directory entry.
            dfd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            if not created and st.st_size > 0:
                # A crash or partial write may have left an unterminated last line.
                rfd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
                try:
                    rst = os.fstat(rfd)
                    if (rst.st_dev, rst.st_ino) != (st.st_dev, st.st_ino):
                        raise AuditConfigError("audit file changed while opening")
                    dirty = os.pread(rfd, 1, st.st_size - 1) != b"\n"
                finally:
                    os.close(rfd)
        except OSError as exc:
            os.close(fd)
            raise AuditConfigError(f"audit file unusable: {type(exc).__name__}") from None
        except BaseException:
            os.close(fd)
            raise
        self._fd: int | None = fd
        self._dirty = dirty  # unterminated last line (crash/partial write): next record starts a new line

    def emit(self, record: dict[str, Any]) -> None:
        if self._fd is None:
            raise AuditError("sink closed")
        data = self._encode(record)
        if self._dirty:
            data = b"\n" + data  # terminate a possibly partial previous line
        try:
            written = os.write(self._fd, data)
            if written != len(data):
                self._dirty = True
                raise AuditError("short write")
            os.fsync(self._fd)
        except OSError:
            self._dirty = True
            raise AuditError("write failed") from None
        self._dirty = False

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None


class DiscardSink:
    """Explicitly records nothing. For tests/embedding that accept having no audit."""

    def emit(self, record: dict[str, Any]) -> None:
        pass

    def close(self) -> None:
        pass


class StreamSink(_Base):
    """Volatile text stream (e.g. stderr). Not durable: only for explicit opt-in/tests."""

    def __init__(self, stream: IO[str]) -> None:
        super().__init__()
        self._stream = stream

    def emit(self, record: dict[str, Any]) -> None:
        data = self._encode(record).decode("ascii")
        try:
            self._stream.write(data)
            self._stream.flush()
        except (OSError, ValueError):
            raise AuditError("write failed") from None

    def close(self) -> None:
        pass


def sink_from_env(env: "os._Environ[str] | dict[str, str]") -> Sink:
    """Explicit configuration or no start. There is no implicit fallback.

    HOMELAB_COMMANDER_AUDIT_FILE   durable file sink
    HOMELAB_COMMANDER_AUDIT_STDERR=1  explicit, volatile stderr sink
    """
    path = env.get("HOMELAB_COMMANDER_AUDIT_FILE") or ""
    volatile = env.get("HOMELAB_COMMANDER_AUDIT_STDERR") or ""
    if path and volatile:
        raise AuditConfigError("configure exactly one audit sink")
    if path:
        return FileSink(path)
    if volatile:
        if volatile != "1":
            raise AuditConfigError("HOMELAB_COMMANDER_AUDIT_STDERR must be 1")
        import sys

        return StreamSink(sys.stderr)
    raise AuditConfigError("no audit sink configured")
