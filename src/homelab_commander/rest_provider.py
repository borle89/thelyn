"""Named REST adapters for Thelyn's common API tools."""
from __future__ import annotations

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .credentials import resolve_token
from .gitea import GiteaError
from .http_headers import api_key_header, configured_headers, resolve_headers
from .rest_multipart import MultipartSpec

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_PATH = re.compile(r"(?:/[A-Za-z0-9_.~-]+)+/?")
_PATH_SLOT = re.compile(r"\{([A-Za-z][A-Za-z0-9_-]*)\}")
_MAX = 1024 * 1024


class RestError(GiteaError):
    """Fixed client-facing errors, omitting URLs, credentials and response bodies."""
    def __init__(self, message, *, error_code=None):
        super().__init__(message)
        self.error_code = error_code



class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _path(value):
    return (isinstance(value, str) and _PATH.fullmatch(value) is not None
            and not {".", ".."}.intersection(value.split("/")))


def _contains(value, token):
    if isinstance(value, str):
        return token in value
    if isinstance(value, list):
        return any(_contains(item, token) for item in value)
    if isinstance(value, dict):
        return any(token in key or _contains(item, token) for key, item in value.items())
    return False


def _operation(base, credential, auth, resource, entry, extra_headers, key_header):
    if (not _name(resource) or not isinstance(entry, dict)
            or set(entry) - {"method", "path", "query", "body", "multipart", "description"}):
        raise ValueError
    method, path = entry["method"], entry["path"]
    if not isinstance(path, str):
        raise ValueError
    slots = _PATH_SLOT.findall(path)
    if len(set(slots)) != len(slots) or not _path(_PATH_SLOT.sub("segment", path)):
        raise ValueError
    if any("{" in p and not _PATH_SLOT.fullmatch(p) for p in path.split("/")):
        raise ValueError
    query, body = entry.get("query", []), entry.get("body", False)
    description = entry.get("description", f"{method} configured REST resource {resource}.")
    if (method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
            or not isinstance(query, list) or not all(map(_name, query))
            or len(set(query)) != len(query) or type(body) is not bool
            or (body and method in ("GET", "HEAD")) or not isinstance(description, str)):
        raise ValueError

    multipart = None
    if "multipart" in entry:
        if body or method in ("GET", "HEAD"):
            raise ValueError
        multipart = MultipartSpec.parse(entry["multipart"], _name)

    required = ({"path": {"type": "object", "additionalProperties": False,
                          "properties": {name: {"type": "string"} for name in slots},
                          "required": slots}} if slots else {})
    if multipart is not None:
        required["multipart"] = multipart.schema()
    optional = {}
    if query:
        optional["query"] = {"type": "object", "additionalProperties": False,
                             "properties": {key: {"type": "string"} for key in query}}
    if body:
        optional["body"] = {"type": "object"}

    def validate(args):
        if not isinstance(args, dict) or not set(required) <= set(args) <= set(required) | set(optional):
            return False
        q, values = args.get("query", {}), args.get("path", {})
        return (isinstance(values, dict) and set(values) == set(slots)
                and all(isinstance(value, str) and value not in ("", ".", "..")
                        and "/" not in value and "\\" not in value and "%" not in value
                        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                        for value in values.values())
                and isinstance(q, dict) and set(q) <= set(query)
                and all(isinstance(value, str) for value in q.values())
                and ("body" not in args or isinstance(args["body"], dict))
                and (multipart is None or multipart.valid(args["multipart"], _MAX)))

    def invoke(**kwargs):
        q = kwargs.get("query", {})
        values = kwargs.get("path", {})
        route = _PATH_SLOT.sub(lambda m: quote(values[m[1]], safe=""), path)
        url = base + route + ("?" + urlencode(q) if q else "")
        headers = {"Accept": "application/json"}
        try:
            values, secrets = resolve_headers(extra_headers, resolve_token)
            headers.update(values)
            if credential:
                auth_header = key_header if auth == "api_key" else "Authorization"
                auth_prefix = "" if auth == "api_key" else f"{auth} "
                values, auth_secrets = resolve_headers({auth_header: (credential, auth_prefix)}, resolve_token)
                headers.update(values)
                secrets.extend(auth_secrets)
        except Exception:
            raise RestError("REST header or credential unavailable") from None
        try:
            data = None
            if multipart is not None:
                headers["Content-Type"], data = multipart.encode(kwargs.get("multipart"), _MAX)
            elif "body" in kwargs:
                data = json.dumps(kwargs["body"], allow_nan=False).encode("utf-8")
                if len(data) > _MAX:
                    raise ValueError
                headers["Content-Type"] = "application/json"
            with build_opener(_NoRedirect()).open(Request(url, data=data, headers=headers, method=method),
                                                   timeout=10) as response:
                raw = response.read(_MAX + 1)
                status = response.status
            if len(raw) > _MAX:
                raise ValueError
            # Refuse a reflected credential rather than return it in MCP output.
            result = json.loads(raw) if raw else None
            if any(_contains(result, token) for token in secrets):
                raise ValueError
            return {"status": status, "data": result}
        except HTTPError as exc:
            # Map only confirmed HTTP response statuses. A transport failure may
            # leave a write's outcome unknown, so do not equate it with rejection.
            code = ("-t/API/003" if exc.code == 429 else
                    "-t/API/004" if exc.code == 503 else
                    "-t/API/001" if 400 <= exc.code < 500 else
                    None)
            raise RestError("REST request failed or response not confirmed", error_code=code) from None
        except (ValueError, TypeError, OSError, RecursionError, HTTPException):
            raise RestError("REST request failed or response not confirmed") from None

    mode = "read" if method in ("GET", "HEAD") else "write"
    return mode, (resource, description, invoke, required, optional, validate)


def configured_rest_providers(environ=None):
    """Return additional provider entries for api_tools; disabled with no config."""
    env = os.environ if environ is None else environ
    source = env.get("HOMELAB_COMMANDER_REST_CONFIG")
    if not source:
        return {}
    try:
        with Path(source).open(encoding="utf-8") as stream:
            config = json.load(stream)
        if not isinstance(config, dict):
            raise ValueError
        providers = {}
        for name, spec in config.items():
            if (not _name(name) or name in {"gitea", "webhook-in", "webhook-out"} or not isinstance(spec, dict)
                    or set(spec) - {"url", "credential_ref", "auth", "resources", "headers", "api_key_header", "protocol"}):
                raise ValueError
            url = urlsplit(spec["url"])
            resources = spec["resources"]
            credential = spec.get("credential_ref")
            auth = spec.get("auth", "Bearer")
            protocol = spec.get("protocol", "rest")
            if protocol not in ("rest", "soap", "websocket"):
                raise ValueError
            schemes = ("wss", "ws") if protocol == "websocket" else ("https", "http")
            if (url.scheme not in schemes or not url.hostname or url.username or url.password or url.query
                    or url.fragment or (url.path not in ("", "/") and not _path(url.path))
                    or not isinstance(resources, dict) or not resources
                    or (credential is not None and (not isinstance(credential, str) or not credential))
                    or auth not in (("Bearer", "token", "api_key", "home_assistant") if protocol == "websocket" else ("Bearer", "token", "api_key"))
                    or (auth == "home_assistant" and not credential)):
                raise ValueError
            if url.port is not None and not 1 <= url.port <= 65535:
                raise ValueError
            base = f"{url.scheme}://{url.netloc}{url.path.rstrip('/') if protocol == 'rest' else url.path}"
            reserved = {"content-type"}
            if protocol == "soap":
                reserved.add("soapaction")
            key_header = None
            if auth == "api_key":
                key_header = api_key_header(spec.get("api_key_header"), reserved)
            elif "api_key_header" in spec:
                raise ValueError
            if credential:
                reserved.add(key_header.lower() if key_header else "authorization")
            extra_headers = configured_headers(spec.get("headers", {}), reserved)
            modes = {"read": [], "write": []}
            for resource, entry in resources.items():
                if protocol == "rest":
                    mode, op = _operation(base, credential, auth, resource, entry, extra_headers, key_header)
                else:
                    from .protocol_provider import protocol_operation
                    mode, op = protocol_operation(protocol, base, credential, auth, resource, entry, extra_headers, key_header)
                modes[mode].append(op)
            providers[name] = {mode: tuple(ops) for mode, ops in modes.items() if ops}
        return providers
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        raise RestError("REST provider configuration invalid") from None
