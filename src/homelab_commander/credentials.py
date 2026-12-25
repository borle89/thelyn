"""Resolve stable credential references to protected, externally mounted token files."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from .proxmox import MAX_CONFIG_BYTES, MAX_TOKEN_BYTES, ProxmoxError, _private_file


def resolve_token(credential_ref: str) -> str:
    """Resolve a reference through a replaceable protected mapping file and read its token."""
    mapping_path = os.environ.get("HOMELAB_COMMANDER_CREDENTIALS_CONFIG")
    if not mapping_path:
        from .openbao_settings import resolve_configured_token
        value = resolve_configured_token(credential_ref)
        if value is not None:
            return value
        raise ProxmoxError("credential mapping unavailable")
    try:
        mapping = json.loads(_private_file(Path(mapping_path), MAX_CONFIG_BYTES))
    except (ValueError, UnicodeDecodeError):
        raise ProxmoxError("credential mapping invalid") from None
    if (not isinstance(mapping, dict) or not {"credentials"} <= set(mapping) <= {"credentials", "vault"}
            or not isinstance(mapping["credentials"], dict)):
        raise ProxmoxError("credential mapping invalid")
    vault = mapping.get("vault")
    if vault is not None:
        if (not isinstance(vault, dict) or not isinstance(vault.get("references"), dict)
                or set(vault["references"]) & set(mapping["credentials"])):
            raise ProxmoxError("vault credential mapping invalid")
        if credential_ref in vault["references"]:
            from .vault import resolve_vault_token

            return resolve_vault_token(vault, credential_ref)
    token_file = mapping["credentials"].get(credential_ref)
    if not isinstance(token_file, str) or not token_file:
        from .openbao_settings import resolve_configured_token
        value = resolve_configured_token(credential_ref)
        if value is not None:
            return value
        raise ProxmoxError("credential reference unavailable")
    try:
        token = _private_file(Path(token_file), MAX_TOKEN_BYTES).decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ProxmoxError("credential invalid") from None
    if not token or "\n" in token or "\r" in token:
        raise ProxmoxError("credential invalid")
    from .secret_mask import remember
    return remember(token)
