"""Independent anchor witness for the approval ledger (docs/WEB-OPERATIONS.md).

The witness is a *separate process under its own OS user with its own private storage*. It holds
the only copy of the rollback anchor (epoch, consumption counter, chain tip, announced consumption)
and accepts exactly two operations on a Unix socket, only from the approval service's uid:

  {"op": "get"}                        -> {"ok": true, "anchor": {...}}
  {"op": "put", "anchor": {...}}       -> {"ok": true} | {"ok": false}

`put` is a compare-and-set against the *stored* state: only the consumption protocol's own moves
(announce, commit) are accepted (`approvals.valid_transition`); the counter can never go down and the
epoch can never change over the socket. Creating or resetting the anchor (`init`, `reset`) is possible
only through the local witness CLI under the witness user; nothing reachable from the MCP user or from
the approval service can do it. Any storage problem, malformed input or timeout is a refusal.

What this module can and cannot guarantee is stated in docs/WEB-OPERATIONS.md: the witness detects a restore of
the approval state *because its own state is not part of that restore*. That separation (own user, own
volume/host, own backup domain) is a deployment property the code cannot prove.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import sys
import time
from typing import Any

from .approval_service import MAX_REQUEST_BYTES, RemoteApprovals, Service
from .approvals import (
    Anchor,
    AnchorBackend,
    ApprovalError,
    _Flock,
    _check_private_dir,
    _fsync_dir,
    _is_int,
    _new_epoch,
    _replace_atomic,
    _write_new,
    anchor_from_obj,
    _anchor_obj,
    fresh_anchor,
    valid_transition,
)

WITNESS_NAME, WITNESS_LOCK, WITNESS_SERVICE_LOCK = "witness.json", "witness.lock", "witness.service.lock"


class WitnessStore:
    """Durable, serialized witness state: {"version":1,"seq":N,"anchor":{...}} in a 0700 directory."""

    def __init__(self, directory: str) -> None:
        if not directory or "\0" in directory:
            raise ApprovalError("witness directory required")
        _check_private_dir(directory)
        self.dir = directory
        self.path = os.path.join(directory, WITNESS_NAME)

    def _lock(self) -> _Flock:
        return _Flock(os.path.join(self.dir, WITNESS_LOCK), blocking=True)

    def _load(self) -> tuple[int, Anchor]:
        from .approvals import _open_private  # same strict open as every other state file

        fd, _ = _open_private(self.path, os.O_RDONLY)
        try:
            raw = os.read(fd, 8192)
        except OSError:
            raise ApprovalError("witness unreadable") from None
        finally:
            os.close(fd)
        try:
            d = json.loads(raw.decode("ascii"))
            if not isinstance(d, dict) or set(d) != {"version", "seq", "anchor"} or d["version"] != 1 \
                    or not _is_int(d["seq"]) or d["seq"] < 0:
                raise ValueError
            return d["seq"], anchor_from_obj(d["anchor"])
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ApprovalError("witness state invalid") from None

    @staticmethod
    def _doc(seq: int, anchor: Anchor) -> bytes:
        return (json.dumps({"version": 1, "seq": seq, "anchor": _anchor_obj(anchor)}, sort_keys=True) + "\n").encode("ascii")

    def get(self) -> Anchor:
        with self._lock():
            return self._load()[1]

    def put(self, new: Anchor) -> bool:
        """Durably store `new` iff it is a valid successor of the stored anchor. Returns only after fsync."""
        with self._lock():
            seq, old = self._load()
            if not valid_transition(old, new):
                return False
            if new != old:
                try:
                    _replace_atomic(self.path, self._doc(seq + 1, new))
                except OSError:
                    raise ApprovalError("witness write failed") from None
            return True

    # --- witness operator only (local CLI, witness user) -------------------------------

    def init(self) -> str:
        with self._lock():
            if os.path.lexists(self.path):
                raise ApprovalError("witness already initialized")
            epoch = _new_epoch()
            try:
                _write_new(self.path, self._doc(0, fresh_anchor(epoch)))
            except OSError:
                raise ApprovalError("witness init failed") from None
            return epoch

    def reset(self, now: float | None = None) -> str:
        """Retire the current state (kept for evidence) and start a fresh epoch at count 0. The
        approval operator must then run `recover`/`init` against the new epoch."""
        with self._lock():
            seq = 0
            if os.path.lexists(self.path):
                seq = self._load()[0] + 1 if self._valid() else 0
                os.rename(self.path, f"{self.path}.retired-{int(time.time() if now is None else now)}-{secrets.token_hex(3)}")
                _fsync_dir(self.dir)
            epoch = _new_epoch()
            try:
                _write_new(self.path, self._doc(seq, fresh_anchor(epoch)))
            except OSError:
                raise ApprovalError("witness reset failed") from None
            return epoch

    def _valid(self) -> bool:
        try:
            self._load()
            return True
        except ApprovalError:
            return False


def handle_request(store: WitnessStore, line: bytes) -> dict[str, Any]:
    """Pure handler; never raises. Only `get` and `put` exist."""
    try:
        req = json.loads(line.decode("ascii"))
        if isinstance(req, dict):
            if req.get("op") == "get" and set(req) == {"op"}:
                return {"ok": True, "anchor": _anchor_obj(store.get())}
            if req.get("op") == "put" and set(req) == {"op", "anchor"}:
                return {"ok": store.put(anchor_from_obj(req["anchor"]))}
    except Exception:  # noqa: BLE001 - one bad request must never stop the witness
        pass
    return {"ok": False}


class WitnessAnchorBackend(AnchorBackend):
    """Approval-service side client. Holds only a socket path; every failure (witness down, refused,
    garbage) is an ApprovalError, i.e. approvals stay blocked."""

    strict_length = True

    def __init__(self, socket_path: str) -> None:
        self._remote = RemoteApprovals(socket_path)

    def read(self) -> Anchor:
        resp = self._remote._ask({"op": "get"})
        if not resp["ok"]:
            raise ApprovalError("anchor unavailable")
        return anchor_from_obj(resp.get("anchor"))

    def write(self, anchor: Anchor) -> None:
        if not self._remote._ask({"op": "put", "anchor": _anchor_obj(anchor)})["ok"]:
            raise ApprovalError("anchor write refused")

    def fresh_epoch(self) -> str:
        a = self.read()
        if a != fresh_anchor(a.epoch):
            raise ApprovalError("witness not freshly reset")
        return a.epoch

    def install_fresh(self, epoch: str) -> None:
        if self.read() != fresh_anchor(epoch):
            raise ApprovalError("witness not freshly reset")

    def retire(self, suffix: str) -> None:
        """Nothing to do: the witness operator retires its own state in `reset`."""


def main(argv: list[str] | None = None) -> int:
    """`homelab-commander-witness --dir D init | reset | serve --socket S --approval-uid N`
    (all as the witness user, which must differ from the approval and MCP users)."""
    import argparse

    p = argparse.ArgumentParser(prog="homelab-commander-witness")
    p.add_argument("--dir", required=True, help="private (0700) witness state directory, ideally an independent volume/host")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="first deployment: create anchor with a new epoch (refuses existing)")
    sub.add_parser("reset", help="retire state, start a new epoch at count 0 (before approvals `recover`)")
    s = sub.add_parser("serve")
    s.add_argument("--socket", required=True)
    s.add_argument("--approval-uid", required=True, type=int, help="the only peer uid allowed to connect")
    ns = p.parse_args(argv)
    try:
        store = WitnessStore(ns.dir)
        if ns.cmd == "init":
            print(store.init())
        elif ns.cmd == "reset":
            print(store.reset())
        else:
            with _Flock(os.path.join(ns.dir, WITNESS_SERVICE_LOCK), blocking=False):
                store.get()  # fail-closed start check
                svc = Service(store, ns.socket, ns.approval_uid, handler=handle_request)
                signal.signal(signal.SIGTERM, lambda *_: setattr(svc, "stopping", True))
                try:
                    svc.serve_forever()
                finally:
                    svc.close()
    except ApprovalError as exc:
        print(f"homelab-commander-witness: refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
