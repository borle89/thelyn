"""OIDC-issued RFC 9068 access-token verification for Thelyn."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier


_USER_AGENT = "homelab-commander-mcp/oauth"
_MAX_JSON_BYTES = 128 * 1024
_JWKS_TTL_SECONDS = 300
_UNKNOWN_KID_RETRY_SECONDS = 30


def _https_url(value: str, *, path: str | None = None) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or (path is not None and parsed.path != path)):
        raise ValueError("OAuth URLs must be absolute HTTPS URLs with the expected path")
    return value


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    resource: str
    scopes: tuple[str, ...]
    client_id: str
    execute_scope: str | None = None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> OidcSettings | None:
        source = os.environ if environ is None else environ
        names = ("COMMANDER_HTTP_OIDC_ISSUER", "COMMANDER_HTTP_OIDC_RESOURCE",
                 "COMMANDER_HTTP_OIDC_SCOPES", "COMMANDER_HTTP_OIDC_CLIENT_ID")
        values = [source.get(name, "").strip() for name in names]
        execute_scope = source.get("COMMANDER_HTTP_OIDC_EXECUTE_SCOPE", "").strip()
        if not any(values) and not execute_scope:
            return None
        if not all(values):
            raise ValueError("Incomplete MCP OAuth resource-server configuration")
        issuer, resource, scopes_text, client_id = values
        _https_url(issuer)
        if urlsplit(issuer).path not in ("", "/") or issuer.endswith("/"):
            raise ValueError("OAuth issuer must be an origin URL without a trailing slash")
        _https_url(resource, path="/mcp")
        if urlsplit(resource).port not in (None, 443):
            raise ValueError("MCP OAuth resource must use the standard HTTPS port")
        scopes = tuple(scopes_text.split())
        if not scopes or len(set(scopes)) != len(scopes) or any('"' in scope or "\\" in scope for scope in scopes):
            raise ValueError("Invalid MCP OAuth scopes")
        if not client_id or len(client_id) > 512 or any(c.isspace() for c in client_id):
            raise ValueError("Invalid MCP OAuth client ID")
        if execute_scope and (execute_scope in scopes or any(c.isspace() or c in '"\\' for c in execute_scope)):
            raise ValueError("Invalid MCP OAuth execution scope")
        return cls(issuer, resource, scopes, client_id, execute_scope or None)

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _get_json(url: str) -> dict:
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(Request(url, headers={"Accept": "application/json", "User-Agent": _USER_AGENT}), timeout=3) as response:
        if response.status != 200:
            raise ValueError("OAuth metadata request failed")
        body = response.read(_MAX_JSON_BYTES + 1)
    if len(body) > _MAX_JSON_BYTES:
        raise ValueError("OAuth metadata is too large")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("OAuth metadata must be an object")
    return result


class OidcTokenVerifier(TokenVerifier):
    """Verify RFC 9068 RS256 tokens against issuer-pinned, cached public JWKS."""

    def __init__(self, settings: OidcSettings, *, fetch_json=_get_json, clock=time.monotonic):
        self.settings = settings
        self._fetch_json = fetch_json
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._expires_at = 0.0
        self._last_fetch = -_UNKNOWN_KID_RETRY_SECONDS
        self._lock = asyncio.Lock()

    def _refresh(self) -> dict[str, jwt.PyJWK]:
        metadata = self._fetch_json(self.settings.issuer + "/.well-known/openid-configuration")
        if metadata.get("issuer") != self.settings.issuer:
            raise ValueError("Unexpected OAuth issuer metadata")
        algorithms = metadata.get("id_token_signing_alg_values_supported")
        if not isinstance(algorithms, list) or "RS256" not in algorithms:
            raise ValueError("OIDC provider does not advertise RS256")
        jwks_uri = metadata.get("jwks_uri")
        if not isinstance(jwks_uri, str):
            raise ValueError("Missing OIDC provider JWKS URI")
        _https_url(jwks_uri)
        if urlsplit(jwks_uri).netloc != urlsplit(self.settings.issuer).netloc:
            raise ValueError("OIDC provider JWKS must use the configured issuer origin")
        jwks = self._fetch_json(jwks_uri)
        raw_keys = jwks.get("keys")
        if not isinstance(raw_keys, list) or not 1 <= len(raw_keys) <= 32:
            raise ValueError("Invalid OIDC provider JWKS")
        keys: dict[str, jwt.PyJWK] = {}
        for item in raw_keys:
            if not isinstance(item, dict) or item.get("kty") != "RSA":
                continue
            if item.get("use") not in (None, "sig") or item.get("alg") not in (None, "RS256"):
                continue
            kid = item.get("kid")
            if not isinstance(kid, str) or not kid or kid in keys:
                raise ValueError("Invalid OIDC provider key ID")
            keys[kid] = jwt.PyJWK.from_dict(item, algorithm="RS256")
        if not keys:
            raise ValueError("No usable OIDC provider signing keys")
        return keys

    async def _key(self, kid: str) -> jwt.PyJWK | None:
        async with self._lock:
            now = self._clock()
            if now >= self._expires_at or (kid not in self._keys and now - self._last_fetch >= _UNKNOWN_KID_RETRY_SECONDS):
                if now - self._last_fetch < _UNKNOWN_KID_RETRY_SECONDS:
                    return None
                self._last_fetch = now
                try:
                    keys = await asyncio.to_thread(self._refresh)
                except Exception:
                    # An expired cache is never used after a failed refresh.
                    if now >= self._expires_at:
                        self._keys = {}
                    return None
                self._keys = keys
                self._last_fetch = now
                self._expires_at = now + _JWKS_TTL_SECONDS
            return self._keys.get(kid)

    async def verify_token(self, token: str) -> AccessToken | None:
        if len(token) > 16384 or token.count(".") != 2:
            return None
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or header.get("typ") != "at+jwt":
                return None
            kid = header.get("kid")
            if not isinstance(kid, str) or not kid:
                return None
            key = await self._key(kid)
            if key is None:
                return None
            claims = jwt.decode(
                token, key.key, algorithms=["RS256"], audience=self.settings.resource,
                issuer=self.settings.issuer, leeway=30,
                # OIDC provider issues "aud" as an array (RFC 7519/9068); PyJWT still requires the
                # configured resource to be one of the audiences.
                options={"require": ["iss", "aud", "exp", "iat", "sub", "client_id", "scope", "jti"]},
            )
            if claims.get("client_id") != self.settings.client_id:
                return None
            if not isinstance(claims.get("sub"), str) or not claims["sub"]:
                return None
            if not isinstance(claims.get("jti"), str) or not claims["jti"]:
                return None
            scope = claims.get("scope")
            if not isinstance(scope, str):
                return None
            granted = scope.split()
            if not set(self.settings.scopes).issubset(granted):
                return None
            return AccessToken(
                token="", client_id=self.settings.client_id, scopes=granted,
                expires_at=int(claims["exp"]), resource=self.settings.resource,
                subject=claims["sub"], claims={"iss": claims["iss"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            return None
