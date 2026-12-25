"""Approval service: the only process that touches grants, ledger and anchor.

Runs under its own OS user (never the MCP user, never an agent user) and listens on a Unix
socket. Each connection carries exactly one JSON line request; the peer's uid (SO_PEERCRED,
kernel-provided) must equal the one configured MCP uid. Requests:

  {"op": "check",   "principal", "action", "class", "params_sha256"}  -> {"ok": true, "grant": {...}} | {"ok": false}
  {"op": "consume", "grant": {...full grant...}}                      -> {"ok": true} | {"ok": false}

The service has no operation that issues, extends or confirms a grant; issuing is the
operator CLI (`homelab-commander-approve`) only. Any malformed, oversized or unexpected input,
any storage problem and any timeout is a refusal. The MCP side (`RemoteApprovals`) maps all of
these to "no approval" and never runs the handler.

Limits (docs/WEB-OPERATIONS.md): the `principal` in a request is what the MCP process claims; the
service authenticates the *process user*, not the individual MCP client. No network transport.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import struct
from typing import Any

from .approvals import (
    DIGEST_RE,
    KNOWN_CLASSES,
    PRINCIPAL_RE,
    ApprovalError,
    ApprovalStore,
    Grant,
    ServiceLock,
    _parse_grant,
    add_anchor_args,
    backend_from_args,
)

MAX_REQUEST_BYTES = 4096
IO_TIMEOUT = 5.0


def _grant_json(g: Grant) -> dict[str, Any]:
    return {"id": g.id, "principal": g.principal, "action": g.action, "class": g.approval_class,
            "params_sha256": g.params_sha256, "issued_at": g.issued_at, "expires_at": g.expires_at}


def handle_request(store: ApprovalStore, line: bytes) -> dict[str, Any]:
    """Pure request handler (peer authentication happens before). Never raises."""
    try:
        req = json.loads(line.decode("ascii"))
        if not isinstance(req, dict):
            return {"ok": False}
        if req.get("op") == "check":
            if (
                set(req) != {"op", "principal", "action", "class", "params_sha256"}
                or not isinstance(req["principal"], str) or not PRINCIPAL_RE.fullmatch(req["principal"])
                or not isinstance(req["action"], str) or not req["action"] or len(req["action"]) > 128
                or not isinstance(req["class"], str) or req["class"] not in KNOWN_CLASSES
                or not isinstance(req["params_sha256"], str) or not DIGEST_RE.fullmatch(req["params_sha256"])
            ):
                return {"ok": False}
            g = store.find_by_digest(req["principal"], req["action"], req["class"], req["params_sha256"])
            return {"ok": True, "grant": _grant_json(g)} if g else {"ok": False}
        if req.get("op") == "consume":
            if set(req) != {"op", "grant"}:
                return {"ok": False}
            g = _parse_grant(req["grant"])
            return {"ok": store.consume(g)}
    except Exception:  # noqa: BLE001 - one malformed request must never stop the service
        pass
    return {"ok": False}


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def check_separation(service_euid: int, mcp_uid: int) -> None:
    """Issuer separation: a service must not run as the user of its only client (MCP user resp. approval user)."""
    if service_euid == mcp_uid:
        raise ApprovalError("service must run under a different OS user than its client")


class Service:
    def __init__(self, store: Any, socket_path: str, mcp_uid: int, enforce_separation: bool = True, handler: Any = None) -> None:
        if enforce_separation:
            check_separation(os.geteuid(), mcp_uid)
        self.store, self.mcp_uid = store, mcp_uid
        self.handler = handler or handle_request
        self.path = socket_path
        old_umask = os.umask(0o117)  # socket file 0660: reachable by the service group only
        try:
            if os.path.lexists(socket_path):
                if not stat.S_ISSOCK(os.lstat(socket_path).st_mode):
                    raise ApprovalError("socket path occupied")
                os.unlink(socket_path)
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(socket_path)
        except OSError:
            raise ApprovalError("socket unusable") from None
        finally:
            os.umask(old_umask)
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self.stopping = False

    def serve_one(self) -> bool:
        """Accept and answer one connection. False on idle timeout."""
        try:
            conn, _ = self.sock.accept()
        except socket.timeout:
            return False
        with conn:
            conn.settimeout(IO_TIMEOUT)
            resp: dict[str, Any] = {"ok": False}
            try:
                if peer_uid(conn) == self.mcp_uid:
                    buf = b""
                    while b"\n" not in buf and len(buf) <= MAX_REQUEST_BYTES:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        buf += chunk
                    if b"\n" in buf and len(buf) <= MAX_REQUEST_BYTES:
                        resp = self.handler(self.store, buf.split(b"\n", 1)[0])
                conn.sendall((json.dumps(resp) + "\n").encode("ascii"))
            except Exception:  # noqa: BLE001 - a bad peer must not stop the service
                pass
        return True

    def serve_forever(self) -> None:
        while not self.stopping:
            self.serve_one()

    def close(self) -> None:
        self.sock.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


class RemoteApprovals:
    """MCP-side client with the same find/consume surface as ApprovalStore. It holds no file
    paths and no credentials; every failure is an ApprovalError (= no approval)."""

    def __init__(self, socket_path: str, timeout: float = IO_TIMEOUT) -> None:
        if not socket_path or "\0" in socket_path:
            raise ApprovalError("approval socket required")
        self.socket_path, self.timeout = socket_path, timeout

    def _ask(self, req: dict[str, Any]) -> dict[str, Any]:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(self.timeout)
            s.connect(self.socket_path)
            s.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode("ascii"))
            buf = b""
            while b"\n" not in buf and len(buf) <= MAX_REQUEST_BYTES:
                chunk = s.recv(1024)
                if not chunk:
                    break
                buf += chunk
            resp = json.loads(buf.split(b"\n", 1)[0].decode("ascii"))
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise ApprovalError("approval service unavailable") from None
        finally:
            s.close()
        if not isinstance(resp, dict) or not isinstance(resp.get("ok"), bool):
            raise ApprovalError("approval service answer invalid")
        return resp

    def find(self, principal: str | None, action: str, approval_class: str, args: dict[str, Any]) -> Grant | None:
        from .approvals import params_digest

        if not principal or not isinstance(principal, str) or approval_class not in KNOWN_CLASSES:
            return None
        resp = self._ask({"op": "check", "principal": principal, "action": action, "class": approval_class,
                          "params_sha256": params_digest(args)})
        if not resp["ok"]:
            return None
        g = _parse_grant(resp.get("grant"))
        if (g.principal, g.action, g.approval_class) != (principal, action, approval_class):
            raise ApprovalError("approval service answer inconsistent")
        return g

    def consume(self, grant: Grant) -> bool:
        return self._ask({"op": "consume", "grant": _grant_json(grant)})["ok"]


def store_from_env(env: "os._Environ[str] | dict[str, str]") -> RemoteApprovals | None:
    """MCP side: HOMELAB_COMMANDER_APPROVAL_SOCKET. Unset: approval-gated tools can never run."""
    path = env.get("HOMELAB_COMMANDER_APPROVAL_SOCKET") or ""
    return RemoteApprovals(path) if path else None


def main(argv: list[str] | None = None) -> int:
    """`homelab-commander-approvald --state-dir D (--witness-socket W | --anchor-dir A --allow-file-anchor) --socket S --mcp-uid N`
    (run as the approval service user; refuses to start if anchor/ledger are inconsistent)."""
    import argparse
    import signal
    import sys

    p = argparse.ArgumentParser(prog="homelab-commander-approvald")
    p.add_argument("--state-dir", required=True)
    add_anchor_args(p)
    p.add_argument("--socket", required=True)
    p.add_argument("--mcp-uid", required=True, type=int, help="the only peer uid allowed to connect")
    ns = p.parse_args(argv)
    try:
        with ServiceLock(ns.state_dir):
            store = ApprovalStore(ns.state_dir, backend_from_args(ns))  # fail-closed start check
            svc = Service(store, ns.socket, ns.mcp_uid)
            signal.signal(signal.SIGTERM, lambda *_: setattr(svc, "stopping", True))
            try:
                svc.serve_forever()
            finally:
                svc.close()
    except ApprovalError as exc:
        print(f"homelab-commander-approvald: refusing to start: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
