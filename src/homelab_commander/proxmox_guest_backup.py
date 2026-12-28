"""Submit one additive Proxmox guest backup through the provider API."""
from __future__ import annotations

import json
import re

from .proxmox_admin import ProxmoxAdminError, _api, _guest_path, guest_arguments

_STORAGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_UPID = re.compile(
    r"UPID:(?P<node>[A-Za-z0-9][A-Za-z0-9-]{0,62}):"
    r"[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:"
    r"vzdump:(?P<vmid>[1-9][0-9]{2,8}):[A-Za-z0-9_.@!+-]{1,128}:"
)


def backup_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) != {"node", "kind", "vmid", "storage"}:
        return False
    return (isinstance(args["storage"], str) and _STORAGE.fullmatch(args["storage"]) is not None
            and guest_arguments({key: args[key] for key in ("node", "kind", "vmid")}))


def guest_backup(args: dict, *, api=None) -> str:
    api = api or _api
    if not backup_arguments(args):
        raise ProxmoxAdminError("provide one exact guest and backup storage")
    node, vmid, storage = args["node"], args["vmid"], args["storage"]
    guest = api(_guest_path(args) + "/status/current")
    if (type(guest) is not dict or guest.get("status") not in ("running", "stopped")
            or guest.get("vmid", vmid) != vmid):
        raise ProxmoxAdminError("Proxmox did not confirm the requested guest")
    available = api(f"/nodes/{node}/storage?content=backup")
    if type(available) is not list or not any(
        type(row) is dict and row.get("storage") == storage
        and type(row.get("active")) in (bool, int) and row["active"] == 1
        and row.get("enabled", 1) == 1 for row in available
    ):
        raise ProxmoxAdminError("requested storage is not active for backups on this node")
    task = api(f"/nodes/{node}/vzdump", submit=True, form={
        "vmid": str(vmid), "storage": storage, "mode": "snapshot", "compress": "zstd", "remove": "0",
    })
    identity = _UPID.fullmatch(task) if isinstance(task, str) else None
    if not identity or identity["node"] != node or int(identity["vmid"]) != vmid:
        raise ProxmoxAdminError("Proxmox did not return a matching backup task; inspect before retrying")
    return json.dumps({"state": "submitted", "node": node, "kind": args["kind"], "vmid": vmid,
                       "storage": storage, "task": task})
