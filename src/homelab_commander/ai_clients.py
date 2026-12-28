"""Revocable named external MCP identities, managed by the existing CE operator."""
from __future__ import annotations

from contextlib import closing,contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sqlite3

from .policy_runtime import Actor,Role


_ID=re.compile(r"[0-9a-f]{32}")
_TOKEN=re.compile(r"thelyn_([0-9a-f]{32})\.([A-Za-z0-9_-]{43})")


class ClientRegistryError(ValueError):
    """Client identity unavailable or invalid."""


def _identity(client_id):
    return Actor("ai:"+client_id,Role.EXTERNAL)


def _token(client_id):
    secret=secrets.token_urlsafe(32)
    value="thelyn_"+client_id+"."+secret
    return value,hashlib.sha256(value.encode("ascii")).hexdigest()


class AiClients:
    def __init__(self,path: str | Path):
        self.path=Path(path)
        # Like approval state, the new registry is private platform state.
        try:
            fd=os.open(self.path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
            try:
                import stat
                info=os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
                        or stat.S_IMODE(info.st_mode)&0o077):
                    raise ClientRegistryError("private client registry required")
            finally:os.close(fd)
        except OSError as exc:
            raise ClientRegistryError("client registry unavailable") from exc
        with self._connect() as db:
            db.execute("""
            CREATE TABLE IF NOT EXISTS ai_clients (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('token','oidc')),
                verifier TEXT, issuer TEXT, oauth_client TEXT, subject TEXT,
                active INTEGER NOT NULL CHECK(active IN (0,1))
            )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS ai_mcp_addresses (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                       "local TEXT NOT NULL, public TEXT NOT NULL)")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ai_active_oidc "
                       "ON ai_clients(issuer,oauth_client,subject) WHERE kind='oidc' AND active=1")

    @contextmanager
    def _connect(self):
        try:
            with closing(sqlite3.connect(self.path,isolation_level=None,timeout=5)) as db:
                yield db
        except (sqlite3.Error,OSError) as exc:
            raise ClientRegistryError("client registry unavailable") from exc

    @staticmethod
    def _operator(actor):
        if not isinstance(actor,Actor) or actor.role is not Role.OPERATOR:
            raise ClientRegistryError("operator identity required")

    @staticmethod
    def _label(label):
        if (not isinstance(label,str) or not label.strip() or label!=label.strip()
                or any(ord(c)<32 or ord(c)==127 for c in label)):
            raise ClientRegistryError("invalid client label")
        return label

    @staticmethod
    def _id(client_id):
        if not isinstance(client_id,str) or not _ID.fullmatch(client_id):
            raise ClientRegistryError("invalid client id")
        return client_id

    def create_token(self,operator: Actor,label: str):
        """Return the one-time token to the authenticated operator only."""
        self._operator(operator);label=self._label(label)
        client_id=secrets.token_hex(16)
        token,verifier=_token(client_id)
        with self._connect() as db:
            db.execute("INSERT INTO ai_clients VALUES(?,?,'token',?,NULL,NULL,NULL,1)",
                       (client_id,label,verifier))
        return client_id,token

    def rotate_token(self,operator: Actor,client_id: str):
        self._operator(operator);self._id(client_id)
        token,verifier=_token(client_id)
        with self._connect() as db:
            changed=db.execute("UPDATE ai_clients SET verifier=? WHERE id=? AND kind='token' AND active=1",
                               (verifier,client_id)).rowcount
        if changed!=1:
            raise ClientRegistryError("active token client not found")
        return token

    def register_oidc(self,operator: Actor,label: str,*,issuer: str,oauth_client: str,subject: str):
        """Explicit configured mapping; actual requests must be verified by OIDC verifier."""
        self._operator(operator);label=self._label(label)
        if not all(isinstance(v,str) and v for v in (issuer,oauth_client,subject)):
            raise ClientRegistryError("OIDC identity tuple required")
        client_id=secrets.token_hex(16)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT id FROM ai_clients WHERE kind='oidc' AND active=1 "
                          "AND issuer=? AND oauth_client=? AND subject=?",
                          (issuer,oauth_client,subject)).fetchone():
                raise ClientRegistryError("OIDC identity already registered")
            db.execute("INSERT INTO ai_clients VALUES(?,?,'oidc',NULL,?,?,?,1)",
                       (client_id,label,issuer,oauth_client,subject))
            db.commit()
        return client_id

    def revoke(self,operator: Actor,client_id: str) -> bool:
        self._operator(operator);self._id(client_id)
        with self._connect() as db:
            return db.execute("UPDATE ai_clients SET active=0,verifier=NULL WHERE id=? AND active=1",
                              (client_id,)).rowcount==1

    def list(self,operator: Actor) -> list[dict]:
        """Operator metadata only; never return token verifiers or plaintext."""
        self._operator(operator)
        with self._connect() as db:
            rows=db.execute("SELECT id,label,kind,issuer,oauth_client,subject,active "
                            "FROM ai_clients ORDER BY rowid").fetchall()
        return [dict(zip(("id","label","kind","issuer","oauth_client","subject","active"),
                         (*row[:-1],bool(row[-1])))) for row in rows]

    def endpoints(self, operator: Actor, *, default=('', '')):
        self._operator(operator)
        with self._connect() as db:
            row = db.execute("SELECT local,public FROM ai_mcp_addresses WHERE singleton=1").fetchone()
        return row if row is not None else default

    def save_initial_local_endpoint(self, operator: Actor, local: str, default_public: str):
        """First setup never replaces an existing address record."""
        self._operator(operator)
        with self._connect() as db:
            return db.execute("INSERT INTO ai_mcp_addresses VALUES(1,?,?) ON CONFLICT(singleton) DO NOTHING",
                              (local, default_public)).rowcount == 1

    def save_endpoints(self, operator: Actor, local: str, public: str):
        self._operator(operator)
        with self._connect() as db:
            db.execute("INSERT INTO ai_mcp_addresses VALUES(1,?,?) ON CONFLICT(singleton) "
                       "DO UPDATE SET local=excluded.local,public=excluded.public", (local, public))

    def identity_names(self, operator: Actor):
        """Stable actor to current name/status, excluding every credential field."""
        self._operator(operator)
        with self._connect() as db:
            rows = db.execute("SELECT id,label,active FROM ai_clients").fetchall()
        return {"ai:" + rid: (label, bool(active)) for rid,label,active in rows}

    def identity_metadata(self, operator: Actor, identity: str):
        """Current registered name and active state, without authentication data."""
        self._operator(operator)
        if not isinstance(identity, str):
            return None
        with self._connect() as db:
            if identity.startswith("ai:") and _ID.fullmatch(identity[3:]):
                row = db.execute("SELECT label,active FROM ai_clients WHERE id=?", (identity[3:],)).fetchone()
                return (row[0], bool(row[1])) if row else None
            if identity.startswith("oidc:"):
                from types import SimpleNamespace
                from .http_mcp_identity import external_actor
                rows = db.execute("SELECT label,active,issuer,oauth_client,subject FROM ai_clients WHERE kind='oidc'").fetchall()
                matches = [(label, bool(active)) for label, active, issuer, client, subject in rows
                           if external_actor(SimpleNamespace(claims={"iss": issuer}, client_id=client,
                                                             subject=subject)).identity == identity]
                return matches[0] if len(matches) == 1 else None
        return None

    def authenticate_token(self,value: str) -> Actor | None:
        match=_TOKEN.fullmatch(value) if isinstance(value,str) else None
        if match is None:return None
        with self._connect() as db:
            row=db.execute("SELECT verifier FROM ai_clients WHERE id=? AND kind='token' AND active=1",
                           (match.group(1),)).fetchone()
        digest=hashlib.sha256(value.encode("ascii")).hexdigest()
        if row is None or not isinstance(row[0],str) or not hmac.compare_digest(row[0],digest):
            return None
        return _identity(match.group(1))

    def resolve_oidc(self,verified) -> Actor | None:
        # Only called with the verified AccessToken from OidcTokenVerifier.
        # Neither headers nor arbitrary decoded token claims select identity.
        issuer=(verified.claims or {}).get("iss")
        client=verified.client_id
        subject=verified.subject
        if not all(isinstance(v,str) and v for v in (issuer,client,subject)):
            return None
        with self._connect() as db:
            row=db.execute("SELECT id FROM ai_clients WHERE kind='oidc' AND active=1 "
                           "AND issuer=? AND oauth_client=? AND subject=?",
                           (issuer,client,subject)).fetchone()
        return _identity(row[0]) if row is not None else None

    def has_oidc(self,verified) -> bool:
        """Distinguish a legacy unmapped subject from an explicitly revoked one."""
        issuer=(verified.claims or {}).get("iss")
        client=verified.client_id
        subject=verified.subject
        with self._connect() as db:
            return db.execute("SELECT id FROM ai_clients WHERE kind='oidc' "
                              "AND issuer=? AND oauth_client=? AND subject=?",
                              (issuer,client,subject)).fetchone() is not None

    def legacy_oidc_allowed(self, actor: Actor) -> bool:
        """A previous legacy verified context stops when its tuple is registered."""
        from types import SimpleNamespace
        from .http_mcp_identity import external_actor
        if actor.role is not Role.EXTERNAL or not actor.identity.startswith("oidc:"):
            return False
        with self._connect() as db:
            rows = db.execute("SELECT issuer,oauth_client,subject FROM ai_clients WHERE kind='oidc'").fetchall()
        return all(actor != external_actor(SimpleNamespace(
            claims={"iss":issuer}, client_id=client, subject=subject)) for issuer,client,subject in rows)

    def active(self,actor: Actor) -> bool:
        if (not isinstance(actor,Actor) or actor.role is not Role.EXTERNAL
                or not actor.identity.startswith("ai:") or not _ID.fullmatch(actor.identity[3:])):
            return False
        with self._connect() as db:
            return db.execute("SELECT id FROM ai_clients WHERE id=? AND active=1",
                              (actor.identity[3:],)).fetchone() is not None

    def active_tokens(self) -> list[Actor]:
        """Trusted continuation worker, stable token clients only."""
        with self._connect() as db:
            rows=db.execute("SELECT id FROM ai_clients WHERE kind='token' AND active=1").fetchall()
        return [_identity(row[0]) for row in rows]
