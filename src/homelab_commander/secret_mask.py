"""Central best-effort masking of known Thelyn secrets before delivery to an AI."""
from __future__ import annotations

import base64
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re

from .proxmox import MAX_CONFIG_BYTES, MAX_TOKEN_BYTES, ProxmoxError, _private_file

_resolved = ContextVar("resolved_credentials", default=None)
_MASK = "[REDACTED]"


def begin():
    return _resolved.set(set())


def end(token):
    _resolved.reset(token)


def remember(value):
    resolved = _resolved.get()
    if resolved is not None and isinstance(value, str) and value:
        resolved.add(value)
    return value


def _read(path):
    if not isinstance(path, str) or not path:
        return None
    try:
        return _private_file(Path(path), MAX_TOKEN_BYTES).decode("utf-8").strip()
    except (UnicodeError, ProxmoxError):
        return None


def known_values(env=None):
    """Only configured Thelyn credential sources, never arbitrary host files."""
    env = os.environ if env is None else env
    values = set(_resolved.get() or ())
    mapping_path = env.get("HOMELAB_COMMANDER_CREDENTIALS_CONFIG")
    if mapping_path:
        try:
            mapping = json.loads(_private_file(Path(mapping_path), MAX_CONFIG_BYTES))
            for path in mapping.get("credentials", {}).values():
                values.add(_read(path))
            values.add(_read(mapping.get("vault", {}).get("auth_token_file")))
        except (ProxmoxError, ValueError, UnicodeError, AttributeError, TypeError):
            pass
    if env.get("HOMELAB_COMMANDER_SSH_STATE"):
        from .host_client import _managed_profiles, HostClientError
        try:
            for profile in _managed_profiles(env).values():
                private = _read(str(profile["directory"] / "identity"))
                if private:
                    values.add(private)
                    # PEM/OpenSSH wraps private-key bytes across multiple lines;
                    # mask these as well for ordinary line-oriented diagnostics.
                    values.update(line for line in private.splitlines()
                                  if len(line) > 16 and not line.startswith("-----"))
        except (HostClientError, KeyError, TypeError, OSError):
            pass
    for key in ("COMMANDER_HTTP_CREDENTIAL_FILE",):
        values.add(_read(env.get(key)))
    if env.get("MCP_PROXY_AUTH_TOKEN"):
        values.add(env["MCP_PROXY_AUTH_TOKEN"])
    try:
        from .openbao_settings import _load
        values.add(_load(env)["token"])
    except (ValueError, OSError):
        pass
    return {v for v in values if isinstance(v, str) and v}


def mask_payload(payload, values=None):
    """Mask text and JSON-shaped text, including recognized encoded content fields.

    This is prevention of accidental disclosure, not a sandbox or proof against
    arbitrary execution behind the MCP boundary.
    """
    values = known_values() if values is None else set(values)
    if not values:
        return payload
    # Longest first avoids partial matches hiding longer values.
    pattern = re.compile("|".join(re.escape(v) for v in sorted(values, key=lambda v: (-len(v), v))))
    def scrub(text):
        return pattern.sub(lambda match: _MASK, text)

    def visit(value, field=""):
        if isinstance(value, dict):
            return {k: visit(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, field) for v in value]
        if not isinstance(value, str):
            return value
        if field in {"content_base64", "content_b64", "data_base64", "data_b64"}:
            try:
                raw = base64.b64decode(value, validate=True)
                if any(secret.encode() in raw for secret in values):
                    return _MASK
            except (ValueError, UnicodeError):
                pass
        if value.lstrip().startswith(("{", "[")):
            try:
                nested = json.loads(value)
                if isinstance(nested, (dict, list)):
                    cleaned = visit(nested)
                    if cleaned != nested:
                        return json.dumps(cleaned, ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        return scrub(value)
    return visit(payload)

