"""Opt-in local credential state for Thelyn web first-run setup.

No MCP bearer or OIDC configuration is read or changed. Callers must provide an installation-owned state directory.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
from hmac import compare_digest
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time


class WebBootstrapError(RuntimeError):
    """Fixed operator-facing error without credentials or filesystem details."""


_CREATE = """
CREATE TABLE IF NOT EXISTS web_operator (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    stage TEXT NOT NULL CHECK(stage IN ('setup', 'ready')),
    salt BLOB NOT NULL,
    digest BLOB NOT NULL,
    username TEXT NOT NULL DEFAULT 'operator',
    expires_at REAL,
    oidc_issuer TEXT,
    oidc_subject TEXT
)
"""
_MAX_PASSWORD_BYTES = 1024
BOOTSTRAP_SECONDS = 15 * 60


def _password_bytes(value: object) -> bytes | None:
    if not isinstance(value, str) or not value or len(value) > _MAX_PASSWORD_BYTES:
        return None
    try:
        raw = value.encode("utf-8")
    except UnicodeError:
        return None
    return raw if 1 <= len(raw) <= _MAX_PASSWORD_BYTES else None


def _derive(value: bytes, salt: bytes) -> bytes:
    return hashlib.scrypt(value, salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)


class WebBootstrap:
    """Persist only salted hashes and consume setup on a committed replacement."""

    def __init__(self, directory: str | Path, *, clock=time.time):
        self.directory = Path(directory)
        self.database = self.directory / "web-operator.sqlite3"
        self.clock = clock

    @contextmanager
    def _connect(self):
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            directory = self.directory.lstat()
            if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                    or stat.S_IMODE(directory.st_mode) & 0o077):
                raise WebBootstrapError("Web operator state must use a private directory")
            fd = os.open(self.database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o077):
                    raise WebBootstrapError("Web operator state must use a private file")
            finally:
                os.close(fd)
            with closing(sqlite3.connect(self.database, isolation_level=None, timeout=5)) as db:
                # Existing ready accounts retain their password and username.
                # Serialize additive migration with first-run operations.
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute(_CREATE)
                    columns = {row[1] for row in db.execute("PRAGMA table_info(web_operator)")}
                    for name, definition in (
                        ("username", "TEXT NOT NULL DEFAULT 'operator'"),
                        ("expires_at", "REAL"),
                        ("oidc_issuer", "TEXT"),
                        ("oidc_subject", "TEXT"),
                    ):
                        if name not in columns:
                            db.execute(f"ALTER TABLE web_operator ADD COLUMN {name} {definition}")
                    # An already-prepared legacy bootstrap stays valid for one
                    # limited setup window, not indefinitely. Ready is untouched.
                    db.execute("UPDATE web_operator SET expires_at=? WHERE stage='setup' AND expires_at IS NULL",
                               (self.clock() + BOOTSTRAP_SECONDS,))
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
                yield db
        except (OSError, sqlite3.Error) as error:
            raise WebBootstrapError("Web operator state unavailable") from error

    def _remember_table(self, db):
        db.execute("CREATE TABLE IF NOT EXISTS web_remembered_session (digest BLOB PRIMARY KEY, username TEXT NOT NULL, expires_at REAL NOT NULL)")
        db.execute("DELETE FROM web_remembered_session WHERE expires_at <= ?", (self.clock(),))

    def remember_session(self, token: str, username: str, seconds: int):
        with self._connect() as db:
            self._remember_table(db)
            db.execute("INSERT INTO web_remembered_session VALUES (?, ?, ?)",
                       (hashlib.sha256(token.encode()).digest(), username, self.clock() + seconds))

    def remembered_username(self, token: str):
        with self._connect() as db:
            self._remember_table(db)
            row = db.execute("SELECT username FROM web_remembered_session WHERE digest = ?",
                             (hashlib.sha256(token.encode()).digest(),)).fetchone()
            operator = self._row(db)
            if operator and operator[0] == "ready" and row and row[0] == operator[3]:
                return row[0]
            return None

    def forget_session(self, token: str):
        with self._connect() as db:
            self._remember_table(db)
            db.execute("DELETE FROM web_remembered_session WHERE digest = ?",
                       (hashlib.sha256(token.encode()).digest(),))

    @staticmethod
    def _row(db):
        return db.execute("SELECT stage, salt, digest, username, expires_at, oidc_issuer, oidc_subject FROM web_operator WHERE id = 1").fetchone()

    def state(self) -> str:
        """Return uninitialized, setup, or ready; never return a secret."""
        with self._connect() as db:
            row = self._row(db)
            return "uninitialized" if row is None else row[0]

    def initialize(self) -> str | None:
        """Generate a fresh short-lived setup password, never reset a ready account."""
        with self._connect() as db:
            row = self._row(db)
            now = self.clock()
            if row is not None and (row[0] == "ready" or row[4] > now):
                return None
            password = secrets.token_urlsafe(24)
            salt = secrets.token_bytes(16)
            digest = _derive(password.encode("ascii"), salt)
            result = db.execute(
                "INSERT INTO web_operator (id, stage, salt, digest, username, expires_at) "
                "VALUES (1, 'setup', ?, ?, 'Admin', ?) ON CONFLICT(id) DO UPDATE "
                "SET salt=excluded.salt,digest=excluded.digest,expires_at=excluded.expires_at "
                "WHERE web_operator.stage='setup' AND web_operator.expires_at<=?",
                (salt, digest, now + BOOTSTRAP_SECONDS, now))
            return password if result.rowcount == 1 else None

    @staticmethod
    def valid_username(value):
        if not isinstance(value, str) or not value or value != value.strip() or ":" in value:
            return False
        try:
            return len(value.encode("utf-8")) <= 128 and all(ord(c) >= 32 and ord(c) != 127 for c in value)
        except UnicodeError:
            return False

    def complete_setup(self, start_password: str, new_password: str, username="operator") -> bool:
        """Set the selected username and consume the start credential atomically.

        The programmatic legacy default is retained; new browser forms supply Admin.
        """
        start, new = _password_bytes(start_password), _password_bytes(new_password)
        if start is None or new is None or compare_digest(start, new) or not self.valid_username(username):
            return False
        with self._connect() as db:
            row = self._row(db)
            if row is None or row[0] != "setup" or row[4] <= self.clock():
                return False
            _, salt, previous, *_ = row
            if not compare_digest(_derive(start, salt), previous):
                return False
            new_salt = secrets.token_bytes(16)
            replacement = _derive(new, new_salt)
            result = db.execute(
                "UPDATE web_operator SET stage='ready', salt=?, digest=?, username=?, expires_at=NULL "
                "WHERE id=1 AND stage='setup' AND salt=? AND digest=? AND expires_at>?",
                (new_salt, replacement, username, salt, previous, self.clock()))
            return result.rowcount == 1

    def username(self):
        with self._connect() as db:
            row = self._row(db)
            return row[3] if row is not None and row[0] == "ready" else None

    def verify_operator(self, password: str, username=None) -> bool:
        """Accept only the committed web operator password and selected username."""
        candidate = _password_bytes(password)
        if candidate is None:
            return False
        with self._connect() as db:
            row = self._row(db)
            return bool(row is not None and row[0] == "ready"
                        and (username is None or username == row[3])
                        and compare_digest(_derive(candidate, row[1]), row[2]))

    def oidc_identity(self):
        with self._connect() as db:
            row = self._row(db)
            return (row[5], row[6]) if row is not None and row[0] == "ready" and row[5] and row[6] else None

    def link_oidc(self, issuer, subject):
        """Link verified provider identity once to the existing ready account."""
        if not all(isinstance(v, str) and 0 < len(v) <= 2048 for v in (issuer, subject)):
            return False
        with self._connect() as db:
            result = db.execute(
                "UPDATE web_operator SET oidc_issuer=?,oidc_subject=? WHERE id=1 AND stage='ready' "
                "AND ((oidc_issuer IS NULL AND oidc_subject IS NULL) OR (oidc_issuer=? AND oidc_subject=?))",
                (issuer, subject, issuer, subject))
            return result.rowcount == 1
