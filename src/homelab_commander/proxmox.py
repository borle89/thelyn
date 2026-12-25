"""Read-only Proxmox guest listing adapter.

Configuration is external so Compose can mount it and its token as read-only files.
Only the fixed cluster resources endpoint is used; HTTPS certificates are verified and redirects are rejected.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import stat
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .targets import current_target

MAX_CONFIG_BYTES = 16 * 1024
MAX_TOKEN_BYTES = 4096


class ProxmoxError(RuntimeError):
    """Safe adapter error; callers receive no connection or credential details."""


class ProxmoxHTTPError(ProxmoxError):
    def __init__(self, status):
        super().__init__("Proxmox request failed")
        self.status = status


def _private_file(path: Path, limit: int | None) -> bytes:
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid() or (limit is not None and info.st_size > limit):
            raise ProxmoxError("protected file rejected")
        chunks = bytearray()
        while limit is None or len(chunks) <= limit:
            chunk = os.read(fd, 65536 if limit is None else min(4096, limit + 1 - len(chunks)))
            if not chunk:
                break
            chunks.extend(chunk)
        if limit is not None and len(chunks) > limit:
            raise ProxmoxError("protected file rejected")
        return bytes(chunks)
    except ProxmoxError:
        raise
    except OSError:
        raise ProxmoxError("protected file unavailable") from None
    finally:
        if fd >= 0:
            os.close(fd)


def _without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read_configuration(path: str, limit: int | None) -> Any:
    try:
        return json.loads(_private_file(Path(path), limit), object_pairs_hook=_without_duplicate_keys)
    except (ValueError, RecursionError):
        raise ProxmoxError("Proxmox configuration invalid") from None


def _target(data: Any) -> tuple[str, str, str | None]:
    if not isinstance(data, Mapping) or not {"url", "credential_ref"} <= set(data) <= {"url", "credential_ref", "ca_file"}:
        raise ProxmoxError("Proxmox configuration invalid")
    url, credential_ref = data["url"], data["credential_ref"]
    if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise ProxmoxError("Proxmox target invalid")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ProxmoxError("Proxmox target invalid") from None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/")
            or "?" in url or "#" in url or port == 0):
        raise ProxmoxError("Proxmox target invalid")
    if url.endswith("/"):
        url = url[:-1]
    if not isinstance(credential_ref, str) or not credential_ref or len(credential_ref) > 128:
        raise ProxmoxError("Proxmox credential reference invalid")
    ca_file = data.get("ca_file")
    if "ca_file" in data and (not isinstance(ca_file, str) or not Path(ca_file).is_absolute()
                              or any(ord(char) < 32 or ord(char) == 127 for char in ca_file)
                              or parsed.scheme != "https"):
        raise ProxmoxError("Proxmox CA file configuration invalid")
    return url, credential_ref, ca_file



def configured_proxmox_targets(environ: Mapping[str, str] | None = None) -> dict[str, dict[str, str]]:
    """Read operator-defined targets, retaining the original single-file format."""
    env = os.environ if environ is None else environ
    config_path = env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG")
    if config_path:
        data = _read_configuration(config_path, None)
        if not isinstance(data, dict):
            raise ProxmoxError("Proxmox targets configuration invalid")
    else:
        legacy_path = env.get("HOMELAB_COMMANDER_PROXMOX_CONFIG")
        if not legacy_path:
            return {}
        data = {"default": _read_configuration(legacy_path, MAX_CONFIG_BYTES)}

    result = {}
    for name, cfg in data.items():
        if not name or name != name.strip() or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ProxmoxError("Proxmox target name invalid")
        url, reference, ca_file = _target(cfg)
        result[name] = {"url": url, "credential_ref": reference}
        if ca_file is not None:
            result[name]["ca_file"] = ca_file
    return result


def _configuration(*, include_ca: bool = False) -> tuple[str, str] | tuple[str, str, str | None]:
    selected = current_target("proxmox")
    if selected is not None:
        return _target(selected) if include_ca else _target(selected)[:2]
    targets = configured_proxmox_targets()
    if not targets:
        raise ProxmoxError("Proxmox configuration unavailable")
    if len(targets) != 1:
        raise ProxmoxError("Proxmox target selection required")
    result = _target(next(iter(targets.values())))
    return result if include_ca else result[:2]

def _https_context(ca_file: str | None = None) -> ssl.SSLContext:
    if ca_file is None:
        return ssl.create_default_context()
    try:
        return ssl.create_default_context(cafile=ca_file)
    except (OSError, ValueError):
        raise ProxmoxError("Proxmox CA file unavailable or invalid") from None


def _request(url: str, token: str, ca_file: str | None = None) -> bytes:
    request = urllib.request.Request(
        url + "/api2/json/cluster/resources?type=vm",
        headers={"Authorization": "PVEAPIToken=" + token, "Accept": "application/json"},
        method="GET",
    )
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=_https_context(ca_file)))
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise ProxmoxError("Proxmox request failed")
            payload = response.read(2 * 1024 * 1024 + 1)
    except ProxmoxError:
        raise
    except urllib.error.HTTPError as exc:
        raise ProxmoxHTTPError(exc.code) from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise ProxmoxError("Proxmox request failed") from None
    if len(payload) > 2 * 1024 * 1024:
        raise ProxmoxError("Proxmox response too large")
    return payload


def cluster_guest_rows() -> list:
    """Read guest inventory once using the configured Proxmox endpoint."""
    url, credential_ref, ca_file = _configuration(include_ca=True)
    from .credentials import resolve_token
    token = resolve_token(credential_ref)
    try:
        data: Any = json.loads(_request(url, token) if ca_file is None else _request(url, token, ca_file))
    except (ValueError, UnicodeDecodeError):
        raise ProxmoxError("Proxmox response invalid") from None
    records = data.get("data") if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise ProxmoxError("Proxmox response invalid")
    return records


def connection_status() -> dict:
    """Locate a connectivity failure using only the configured endpoint and CA."""
    try:
        url, _, ca_file = _configuration(include_ca=True)
        parsed = urlsplit(url)
        host = parsed.hostname
        tls = parsed.scheme == "https"
        port = parsed.port or (443 if tls else 80)
    except (ProxmoxError, ValueError):
        return {"stage": "configuration", "status": "invalid_target_configuration"}
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return {"stage": "dns", "status": "name_resolution_failed"}
    try:
        raw = socket.create_connection((host, port), timeout=4)
    except OSError:
        return {"stage": "tcp", "status": "connection_failed"}
    try:
        link = raw
        if tls:
            try:
                link = _https_context(ca_file).wrap_socket(raw, server_hostname=host)
            except (OSError, ProxmoxError):
                return {"stage": "tls", "status": "handshake_failed"}
        conn = http.client.HTTPConnection(host, port, timeout=4)
        conn.sock = link
        try:
            conn.request("GET", "/api2/json/version")
            with conn.getresponse() as response:
                return {"stage": "http", "status": "responded", "http_status": response.status,
                        "tls_verified": tls}
        except (OSError, http.client.HTTPException):
            return {"stage": "http", "status": "response_failed"}
        finally:
            conn.close()
    finally:
        raw.close()


def list_guests(kind: str) -> str:
    """Return a bounded JSON list for the requested resource kind (vm/container)."""
    if kind not in ("vm", "container"):
        raise ProxmoxError("unsupported guest kind")
    records = cluster_guest_rows()
    expected = "qemu" if kind == "vm" else "lxc"
    result = []
    for record in records:
        if not isinstance(record, dict) or record.get("type") != expected:
            continue
        result.append({key: record[key] for key in ("vmid", "name", "node", "status", "cpu", "maxmem", "maxdisk") if key in record})
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
