"""Read one configured KV v2 token from an optional OpenBao service."""
from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .proxmox import MAX_TOKEN_BYTES, ProxmoxError, _private_file

_ROUTE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")
_MAX_REPLY = 16384


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_vault_token(config, reference):
    try:
        if set(config) != {"url", "auth_token_file", "mount", "references"}:
            raise ValueError
        url = urlsplit(config["url"])
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError
        mount, path = config["mount"], config["references"][reference]
        if not (_ROUTE.fullmatch(mount) and _ROUTE.fullmatch(path)):
            raise ValueError
        auth = _private_file(Path(config["auth_token_file"]), MAX_TOKEN_BYTES).decode("ascii").strip()
        if not auth or any(c.isspace() for c in auth):
            raise ValueError
        req = Request(f"https://{url.netloc}/v1/{mount}/data/{path}",
                      headers={"X-Vault-Token": auth, "Accept": "application/json"})
        with build_opener(_NoRedirect()).open(req, timeout=5) as reply:
            body = reply.read(_MAX_REPLY + 1)
        if len(body) > _MAX_REPLY:
            raise ValueError
        value = json.loads(body)["data"]["data"]["token"]
        if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_TOKEN_BYTES:
            raise ValueError
        value = value.strip()
        if not value or "\n" in value or "\r" in value:
            raise ValueError
        from .secret_mask import remember
        remember(auth)
        return remember(value)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, URLError, ProxmoxError):
        raise ProxmoxError("vault credential unavailable") from None
