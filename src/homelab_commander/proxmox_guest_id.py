"""Read Proxmox's next VMID, or confirm one exact VMID at query time."""
import json
import re
from urllib.parse import urlencode

from .proxmox_admin import ProxmoxAdminError, _api


def _valid_vmid(value) -> bool:
    return type(value) is int and 100 <= value <= 999999999


def guest_id_arguments(args: dict) -> bool:
    return isinstance(args, dict) and (not args or (set(args) == {"vmid"} and _valid_vmid(args["vmid"])))


def guest_id(args: dict) -> str:
    """Return a point-in-time observation; never reserve or allocate an ID."""
    if not guest_id_arguments(args):
        raise ProxmoxAdminError("provide no arguments or one integer VMID from 100 to 999999999")
    target = args.get("vmid")
    route = "/cluster/nextid"
    if target is not None:
        route += "?" + urlencode({"vmid": target})
    value = _api(route)
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{2,8}", value):
        value = int(value)
    if not _valid_vmid(value) or (target is not None and value != target):
        raise ProxmoxAdminError("Proxmox did not confirm the requested VMID")
    return json.dumps({"vmid": value, "state": "available_at_query", "reserved": False})
