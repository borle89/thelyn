"""Verified HTTP MCP identity translation, never caller payload assertions."""
from __future__ import annotations

import base64
import hashlib
import json

from .policy_runtime import Actor, Role


def external_actor(verified) -> Actor:
    """Translate the existing verifier's validated access-token claims.

    The issuer, OAuth client id and subject form a stable pseudonymous
    external identity. A shared OAuth client is not yet a registered
    per-AI-client account; this does not promote anyone to human operator.
    The verifier must run before this function. Do not call it on decoded
    unverified claims or headers.
    """
    issuer = (verified.claims or {}).get("iss")
    client = verified.client_id
    subject = verified.subject
    if not all(isinstance(v, str) and v for v in (issuer, client, subject)):
        raise ValueError("verified MCP identity incomplete")
    raw = json.dumps([issuer, client, subject], ensure_ascii=True,
                     separators=(",", ":")).encode()
    # Full SHA-256 in base64url also fits the existing audit identity format.
    identity = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
    return Actor("oidc:" + identity, Role.EXTERNAL)
