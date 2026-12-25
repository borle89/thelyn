"""Local approval-issuance socket for the explicitly configured operator web process.

The MCP approval socket continues to accept check/consume only. This service is
run by the existing approval issuer account and accepts a distinct web UID.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
from socketserver import StreamRequestHandler, UnixStreamServer
import struct
import sys

from .approvals import (ApprovalError, KNOWN_CLASSES, MAX_TTL_SECONDS, PRINCIPAL_RE,
                        add_anchor_args, backend_from_args, issue_grant, params_digest)

_LIMIT = 16384


def _validate(body):
    if not isinstance(body, dict) or set(body) != {"principal", "action", "class", "parameters", "ttl"}:
        raise ApprovalError("invalid issuance request")
    principal, action, cls, parameters, ttl = (body[x] for x in ("principal", "action", "class", "parameters", "ttl"))
    if (not isinstance(principal, str) or not PRINCIPAL_RE.fullmatch(principal)
            or not isinstance(action, str) or not action or len(action) > 160 or not action.isprintable()
            or not isinstance(cls, str) or cls not in KNOWN_CLASSES or not isinstance(parameters, dict)
            or type(ttl) is not int or not 1 <= ttl <= MAX_TTL_SECONDS):
        raise ApprovalError("invalid issuance request")
    params_digest(parameters)
    return dict(principal=principal, action=action, approval_class=cls, args=parameters, ttl_seconds=ttl)


def _line(stream):
    data = stream.readline(_LIMIT + 1)
    if not data.endswith(b"\n") or len(data) > _LIMIT:
        raise ApprovalError("invalid issuance message")
    return json.loads(data)


def issue_via_socket(path, request):
    _validate(request)
    raw = json.dumps(request, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if len(raw) > _LIMIT:
        raise ApprovalError("issuance request too large")
    with socket.socket(socket.AF_UNIX) as con:
        con.settimeout(4)
        con.connect(path)
        con.sendall(raw)
        with con.makefile("rb") as stream:
            out = _line(stream)
    if not isinstance(out, dict) or not isinstance(out.get("grant"), str) or not isinstance(out.get("expires"), int):
        raise ApprovalError("approval not issued")
    return out


class IssuerServer(UnixStreamServer):
    def __init__(self, path, *, web_uid, mcp_uid, state_dir, anchor):
        if web_uid < 0 or mcp_uid < 0 or len({web_uid, mcp_uid, os.geteuid()}) != 3:
            raise ApprovalError("issuer, web and MCP process identities must be distinct")
        self.web_uid, self.state_dir, self.anchor = web_uid, state_dir, anchor
        super().__init__(path, _Issue)
        try:
            os.chmod(path, 0o660)
        except OSError:
            self.server_close()
            raise

    def server_bind(self):
        # Create with no group/other access before the deliberate mode change.
        old = os.umask(0o177)
        try:
            super().server_bind()
        finally:
            os.umask(old)


class _Issue(StreamRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        try:
            _, peer, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer != self.server.web_uid:
                return
            fields = _validate(_line(self.rfile))
            result = issue_grant(self.server.state_dir, self.server.anchor, **fields)
            reply = {"grant": result.id, "expires": result.expires_at}
        except (ApprovalError, OSError, ValueError, TypeError, RecursionError):
            reply = {"error": "approval not issued"}
        try:
            self.wfile.write(json.dumps(reply).encode() + b"\n")
        except OSError:
            return


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--socket", required=True, help="Local socket in a dedicated directory")
    p.add_argument("--state-dir", required=True)
    p.add_argument("--web-uid", type=int, required=True)
    p.add_argument("--mcp-uid", type=int, required=True)
    add_anchor_args(p)
    ns = p.parse_args(argv)
    path = Path(ns.socket)
    if not path.is_absolute():
        p.error("--socket must be an absolute path")
    try:
        anchor = backend_from_args(ns)
        server = IssuerServer(str(path), web_uid=ns.web_uid, mcp_uid=ns.mcp_uid,
                              state_dir=ns.state_dir, anchor=anchor)
        def stop(*_):
            raise KeyboardInterrupt
        previous = signal.signal(signal.SIGTERM, stop)
        try:
            with server:
                server.serve_forever()
        finally:
            signal.signal(signal.SIGTERM, previous)
            path.unlink(missing_ok=True)
    except KeyboardInterrupt:
        return 0
    except (OSError, ApprovalError):
        print("commander: web approval issuer unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
