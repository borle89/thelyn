"""Optional OpenID Connect login for the native web UI, independent of MCP OAuth."""
from __future__ import annotations

import base64
import hashlib
from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
import json
from pathlib import Path
import secrets
from threading import Lock
from time import monotonic
from urllib.parse import quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class OIDCError(ValueError):
    """Fixed public failure; upstream errors and tokens must not reach the browser."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _url(value):
    if not isinstance(value, str) or any(not 33 <= ord(c) <= 126 for c in value):
        raise OIDCError("expected an HTTPS URL")
    p = urlsplit(value)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise OIDCError("expected an HTTPS URL")
    return value


def _request(url, fields=None, credentials=None):
    headers = {"Accept": "application/json"}
    if credentials is not None:
        raw = ":".join(quote_plus(v, safe="") for v in credentials).encode("ascii")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    data = urlencode(fields).encode("ascii") if fields is not None else None
    with build_opener(_NoRedirect()).open(Request(_url(url), data=data, headers=headers), timeout=5) as reply:
        raw = reply.read(262145)
    value = json.loads(raw) if len(raw) <= 262144 else None
    if not isinstance(value, dict):
        raise OIDCError("invalid provider response")
    return value


def _claims(token, keys, issuer, client_id, nonce, access_token):
    # Reuse the established JWT verifier shipped in Thelyn's HTTPS image.
    import jwt

    if not isinstance(token, str) or len(token) > 32768:
        raise OIDCError("invalid ID token")
    header = jwt.get_unverified_header(token)
    alg = header.get("alg")
    kid = header.get("kid")
    if alg not in {"RS256", "ES256"} or (kid is not None and not isinstance(kid, str)):
        raise OIDCError("invalid ID token")
    candidates = [k for k in keys.get("keys", []) if isinstance(k, dict)
                  and (kid is None or k.get("kid") == kid) and k.get("use", "sig") == "sig"
                  and k.get("alg", alg) == alg]
    if len(candidates) != 1:
        raise OIDCError("no unambiguous ID token key")
    key = jwt.PyJWK.from_dict(candidates[0], algorithm=alg)
    claims = jwt.decode(token, key.key, algorithms=[alg], issuer=issuer, audience=client_id,
                        leeway=30, options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]})
    if not isinstance(claims["nonce"], str) or not compare_digest(claims["nonce"].encode(), nonce.encode()):
        raise OIDCError("OIDC nonce differs")
    audience = claims["aud"]
    if claims.get("azp", client_id) != client_id or (
            isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client_id):
        raise OIDCError("OIDC authorized party differs")
    if "at_hash" in claims:
        if not isinstance(access_token, str) or not isinstance(claims["at_hash"], str):
            raise OIDCError("invalid OIDC access token hash")
        digest = base64.urlsafe_b64encode(hashlib.sha256(access_token.encode("ascii")).digest()[:16]).rstrip(b"=")
        if not compare_digest(claims["at_hash"].encode(), digest):
            raise OIDCError("invalid OIDC access token hash")
    return claims


def cookie(name, value, lifetime):
    return f"{name}={value}; Path=/; Max-Age={lifetime}; Secure; HttpOnly; SameSite=Lax"


def cookie_value(headers, name):
    if len(headers) != 1 or len(headers[0]) > 4096:
        return None
    try:
        values = SimpleCookie()
        values.load(headers[0])
        entry = values.get(name)
        return entry.value if entry else None
    except (CookieError, ValueError, KeyError):
        return None


FLOW_COOKIE = "__Host-commander_oidc_flow"
SESSION_COOKIE = "__Host-commander_web"
FLOW_SECONDS = 300
SESSION_SECONDS = 8 * 60 * 60


class WebOIDC:
    def __init__(self, issuer, client_id, subject, redirect_uri, secret=None, *,
                 request=_request, validate=_claims, account=None):
        self.issuer = _url(issuer)
        self.redirect_uri = _url(redirect_uri)
        if urlsplit(self.redirect_uri).path != "/oidc/callback" or not client_id or (not subject and account is None):
            raise OIDCError("invalid OIDC web client settings")
        self.client_id, self.subject, self.secret = client_id, subject, secret
        self.request, self.validate = request, validate
        self.account = account
        self.lock = Lock()
        self.flows, self.sessions = {}, {}

    @classmethod
    def from_env(cls, env, account=None):
        prefix = "HOMELAB_COMMANDER_WEB_OIDC_"
        values = [env.get(prefix + k, "") for k in ("ISSUER", "CLIENT_ID", "SUBJECT", "REDIRECT_URI", "CLIENT_SECRET_FILE")]
        if not any(values):
            return None
        issuer, client_id, subject, callback, secret_path = values
        # Import only on opt-in. Prefer protecting the configured secret with the existing file mount.
        try:
            import jwt.algorithms  # noqa: F401
            secret = Path(secret_path).read_text(encoding="utf-8").strip() if secret_path else None
        except (ImportError, OSError, UnicodeError) as error:
            raise OIDCError("OIDC dependency or client secret unavailable") from error
        if secret_path and not secret:
            raise OIDCError("configured client secret is empty")
        return cls(issuer, client_id, subject, callback, secret, account=account)

    def metadata(self):
        value = self.request(self.issuer.rstrip("/") + "/.well-known/openid-configuration")
        if value.get("issuer") != self.issuer:
            raise OIDCError("provider issuer differs")
        return tuple(_url(value[key]) for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"))

    @staticmethod
    def _insert(records, key, value, capacity):
        now = monotonic()
        for old in [old for old, entry in records.items() if entry[0] <= now]:
            del records[old]
        if len(records) >= capacity:
            raise OIDCError("OIDC state is busy")
        records[key] = value

    def identity(self):
        # A previously configured subject was already the operator's approved
        # Pocket ID binding. Preserve it until its first verified migration.
        saved = self.account.oidc_identity() if self.account else None
        if saved is not None:
            return saved
        return (self.issuer, self.subject) if self.subject else None

    def begin(self, *, link=False):
        if link:
            if self.account is None or self.account.state() != "ready" or self.identity() is not None:
                raise OIDCError("identity already linked or account unavailable")
        elif self.identity() is None:
            raise OIDCError("link the operator identity first")
        authorization, token_endpoint, jwks_uri = self.metadata()
        flow, state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(4))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        with self.lock:
            self._insert(self.flows, flow, (monotonic() + FLOW_SECONDS, state, nonce, verifier, token_endpoint, jwks_uri, link), 256)
        query = urlencode(dict(response_type="code", scope="openid", client_id=self.client_id,
                               redirect_uri=self.redirect_uri, state=state, nonce=nonce,
                               code_challenge_method="S256", code_challenge=challenge))
        return authorization + "?" + query, cookie(FLOW_COOKIE, flow, FLOW_SECONDS)

    def finish(self, flow, state, code, *, allow_link=False):
        if not flow or not state or not code:
            raise OIDCError("OIDC flow not found")
        with self.lock:
            stored = self.flows.pop(flow, None)
        if not stored or stored[0] <= monotonic() or stored[1] != state:
            raise OIDCError("OIDC flow not found")
        _, _, nonce, verifier, endpoint, keys_url, link = stored
        fields = dict(grant_type="authorization_code", code=code, redirect_uri=self.redirect_uri, code_verifier=verifier)
        credentials = None
        if self.secret is None:
            fields["client_id"] = self.client_id
        else:
            credentials = (self.client_id, self.secret)
        token = self.request(endpoint, fields, credentials)
        claims = self.validate(token["id_token"], self.request(keys_url),
                               self.issuer, self.client_id, nonce, token.get("access_token"))
        issuer, subject = claims.get("iss"), claims.get("sub")
        if issuer != self.issuer or not isinstance(subject, str) or not subject or len(subject) > 2048:
            raise OIDCError("identity not linked")
        identity = (issuer, subject)
        if link:
            # Linking requires the already authenticated local browser session
            # at callback as well as initiation; never use display names.
            if not allow_link or self.account is None or self.identity() is not None or not self.account.link_oidc(*identity):
                raise OIDCError("identity not linked")
        elif identity != self.identity():
            raise OIDCError("identity not linked")
        elif self.account is not None and not self.account.link_oidc(*identity):
            raise OIDCError("identity not linked")
        session = secrets.token_urlsafe(32)
        with self.lock:
            self._insert(self.sessions, session, (monotonic() + SESSION_SECONDS,), 256)
        return cookie(SESSION_COOKIE, session, SESSION_SECONDS)

    def valid(self, headers):
        session = cookie_value(headers, SESSION_COOKIE)
        with self.lock:
            entry = self.sessions.get(session)
            return bool(entry and entry[0] > monotonic())

    def logout(self, headers):
        session = cookie_value(headers, SESSION_COOKIE)
        with self.lock:
            self.sessions.pop(session, None)
        return cookie(SESSION_COOKIE, "", 0)
