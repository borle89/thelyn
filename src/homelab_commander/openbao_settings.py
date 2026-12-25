"""Operator-configured optional KV v2 credential store."""
from __future__ import annotations

import json
import os
import re
import ssl
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, Request, build_opener

from .proxmox import MAX_TOKEN_BYTES, ProxmoxError, _private_file
from .vault import _NoRedirect, _ROUTE

_DEFAULT = {"enabled": False, "address": "", "mount": "secret", "path": "thelyn", "token": "", "ca_certificate": ""}
_LIMIT = 65536
_CA_LIMIT = 32768
_PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


def _path(env):
    directory = env.get("HOMELAB_COMMANDER_TARGET_PROFILES_DIR")
    return Path(directory) / "openbao-settings.json" if directory else None


def _load(env):
    path = _path(env)
    if path is None or not path.exists():
        return dict(_DEFAULT)
    try:
        config = json.loads(_private_file(path, _LIMIT))
        # Older installations lack the optional public CA field.
        if not isinstance(config, dict) or set(config) not in (set(_DEFAULT), set(_DEFAULT) - {"ca_certificate"}):
            raise ValueError
        return _validate(dict(_DEFAULT, **config))
    except (ValueError, TypeError, UnicodeError, ProxmoxError):
        raise ValueError("OpenBao configuration unavailable") from None


def _tls_context(certificate):
    context = ssl.create_default_context()
    if certificate:
        context.load_verify_locations(cadata=certificate)
    return context


def _validate_certificate(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > _CA_LIMIT:
        raise ValueError("Invalid OpenBao public certificate")
    value = value.strip()
    if value:
        certs = _PEM_CERT.findall(value)
        if not certs or _PEM_CERT.sub("", value).strip():
            raise ValueError("Only public PEM certificate(s) are accepted")
        try:
            _tls_context(value)
        except (ssl.SSLError, ValueError):
            raise ValueError("Invalid OpenBao public certificate") from None
    return value


def _validate(config):
    if type(config["enabled"]) is not bool:
        raise ValueError("Invalid OpenBao settings")
    for field in ("address", "mount", "path", "token"):
        if not isinstance(config[field], str):
            raise ValueError("Invalid OpenBao settings")
    addr = config["address"]
    if addr or config["enabled"]:
        try:
            url = urlsplit(addr)
            url.port
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.path not in ("", "/") or url.query or url.fragment):
                raise ValueError
        except ValueError:
            raise ValueError("OpenBao needs an HTTPS server address") from None
    if not _ROUTE.fullmatch(config["mount"]) or not _ROUTE.fullmatch(config["path"]):
        raise ValueError("Invalid OpenBao mount or path")
    auth = config["token"]
    if (auth and (not auth.isascii() or any(c.isspace() for c in auth)
                     or len(auth.encode()) > MAX_TOKEN_BYTES)) or (config["enabled"] and not auth):
        raise ValueError("Valid OpenBao access token required")
    config["ca_certificate"] = _validate_certificate(config["ca_certificate"])
    return config


def _view(config):
    return {k: v for k, v in config.items() if k != "token"} | {"token_configured": bool(config["token"])}


def _request(config, route, payload=None):
    req = Request(config["address"].rstrip("/") + "/v1/" + route,
                  data=json.dumps(payload).encode() if payload is not None else None,
                  headers={"X-Vault-Token": config["token"], "Accept": "application/json",
                           "Content-Type": "application/json"})
    # Standard trust by default; optional public CA/cert applies only to OpenBao.
    context = _tls_context(config.get("ca_certificate", ""))
    with build_opener(_NoRedirect(), HTTPSHandler(context=context)).open(req, timeout=5) as reply:
        body = reply.read(_LIMIT + 1)
    if len(body) > _LIMIT:
        raise ValueError("OpenBao reply too large")
    return json.loads(body) if body else {}


def _route(config, reference):
    if not isinstance(reference, str) or not _ROUTE.fullmatch(reference):
        raise ValueError("Invalid credential reference")
    return config["mount"] + "/data/" + config["path"] + "/" + reference


def _check_value(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > MAX_TOKEN_BYTES or "\n" in value or "\r" in value:
        raise ValueError("Invalid credential value")
    return value.strip()


def resolve_configured_token(reference, env=None):
    """Return None if optional storage is disabled; otherwise resolve scoped token."""
    try:
        config = _load(os.environ if env is None else env)
        if not config["enabled"]:
            return None
        value = _check_value(_request(config, _route(config, reference))["data"]["data"]["token"])
        from .secret_mask import remember
        remember(value)
        return value
    except (ValueError, OSError, URLError, KeyError, TypeError, AttributeError):
        raise ProxmoxError("vault credential unavailable") from None


def actions(env):
    path = _path(env)
    if path is None:
        return None

    def status():
        return _view(_load(env))

    def save(*, enabled, address, mount, path, token=None, ca_certificate=None):
        config = _load(env)
        settings = _validate(dict(enabled=enabled, address=address.strip(), mount=mount.strip(),
                                  path=path.strip(), token=token.strip() if token else config["token"],
                                  ca_certificate=config["ca_certificate"] if ca_certificate is None else ca_certificate))
        destination = _path(env)
        fd, tmp = tempfile.mkstemp(prefix=".openbao-", dir=destination.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(settings, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, destination)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return _view(settings)

    def test():
        try:
            config = _load(env)
            if not config["enabled"]:
                raise ValueError
            route = _route(config, "connection-test")
            # No secret is read or written by this test. Validate assigned namespace capabilities.
            reply = _request(config, "sys/capabilities-self", {"paths": [route]})
            capabilities = reply.get("data", {}).get(route, reply.get("capabilities", []))
            if not isinstance(capabilities, list) or not {"read", "create", "update"}.issubset(capabilities):
                raise ValueError
            return {"ok": True, "message": "OpenBao credentials access verified"}
        except URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                return {"ok": False, "message": "OpenBao TLS certificate verification failed", "reason": "tls_certificate"}
            return {"ok": False, "message": "OpenBao connection or permissions unavailable"}
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            return {"ok": False, "message": "OpenBao connection or permissions unavailable"}

    def store(reference, value):
        try:
            config = _load(env)
            if not config["enabled"]:
                raise ValueError
            value = _check_value(value)
            route = _route(config, reference)
            # Do not overwrite another application's fields; CAS detects concurrent writes.
            try:
                record = _request(config, route)["data"]
                data, version = dict(record["data"]), record["metadata"]["version"]
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                data, version = {}, 0
            data["token"] = value
            _request(config, route, {"data": data, "options": {"cas": version}})
            from .secret_mask import remember
            remember(value)
            return {"ok": True, "message": "Credential stored"}
        except (ValueError, OSError, URLError, KeyError, TypeError, AttributeError):
            return {"ok": False, "message": "OpenBao credential storage failed"}

    return {"status": status, "save": save, "test": test, "store": store}

