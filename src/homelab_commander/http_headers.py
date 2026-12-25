"""Common validation and runtime resolution for configured HTTP target headers."""
from __future__ import annotations

import re

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_FRAMING = frozenset({"host", "content-length", "transfer-encoding", "connection"})


def header_name(name, reserved=()):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Invalid HTTP header name")
    if name.lower() in _FRAMING or name.lower() in reserved:
        raise ValueError("HTTP header belongs to the transport")
    return name


def api_key_header(value, reserved=()):
    if value is None or value == "":
        value = "X-API-KEY"
    return header_name(value, reserved)


def _value(value):
    if (not isinstance(value, str)
            or any(ord(char) < 32 or ord(char) == 127 or ord(char) > 255 for char in value)):
        raise ValueError("Invalid HTTP header value")
    return value


def configured_headers(entries, reserved=()):
    if not isinstance(entries, dict):
        raise ValueError("Invalid HTTP headers")
    parsed = {}
    seen = set()
    for name, config in entries.items():
        name = header_name(name, reserved)
        if name.lower() in seen:
            raise ValueError("Duplicate HTTP header name")
        seen.add(name.lower())
        if isinstance(config, str):
            parsed[name] = _value(config)
        elif (isinstance(config, dict) and {"credential_ref"} <= config.keys() <= {"credential_ref", "prefix"}
                and isinstance(config["credential_ref"], str) and config["credential_ref"]):
            parsed[name] = (config["credential_ref"], _value(config.get("prefix", "")))
        else:
            raise ValueError("Invalid HTTP header configuration")
    return parsed


def resolve_headers(parsed, resolve_token):
    values, secrets = {}, []
    for name, config in parsed.items():
        if isinstance(config, tuple):
            reference, prefix = config
            token = resolve_token(reference)
            if not isinstance(token, str) or not token:
                raise ValueError("HTTP header credential unavailable")
            values[name] = _value(prefix + token)
            secrets.append(token)
        else:
            values[name] = config
    return values, secrets
