"""Submit an in-memory pause or resume for exactly one QEMU guest."""
from __future__ import annotations

import json
import re

from .proxmox_admin import ProxmoxAdminError, _api, guest_arguments

_ACTIONS = {"suspend": ("running", "qmpause"), "resume": ("paused", "qmresume")}
_UPID = re.compile(
    r"UPID:(?P<node>[A-Za-z0-9][A-Za-z0-9-]{0,62}):"
    r"[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:"
    r"(?P<worker>qmpause|qmresume):(?P<vmid>[1-9][0-9]{2,8}):"
    r"[A-Za-z0-9_.@!+-]{1,128}:"
)


def qemu_pause_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) != {"node", "vmid", "action"}:
        return False
    return (isinstance(args["action"], str) and args["action"] in _ACTIONS
            and guest_arguments({"node": args["node"], "kind": "vm", "vmid": args["vmid"]}))


def qemu_pause(args: dict) -> str:
    if not qemu_pause_arguments(args):
        raise ProxmoxAdminError("invalid QEMU pause or resume request")
    node, vmid, action = args["node"], args["vmid"], args["action"]
    expected, worker = _ACTIONS[action]
    path = f"/nodes/{node}/qemu/{vmid}/status"
    current = _api(path + "/current")
    if (type(current) is not dict or current.get("status") != "running"
            or current.get("qmpstatus") != expected or current.get("lock")):
        raise ProxmoxAdminError("QEMU guest is not in the expected unlocked in-memory state")
    task = _api(path + "/" + action, submit=True)
    identity = _UPID.fullmatch(task) if isinstance(task, str) else None
    if (not identity or identity["node"] != node or identity["worker"] != worker
            or int(identity["vmid"]) != vmid):
        raise ProxmoxAdminError("Proxmox did not return a matching QEMU task; check before retrying")
    return json.dumps({"state": "submitted", "node": node, "task": task})
