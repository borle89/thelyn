"""Restore a selected Proxmox backup only into a new guest ID."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, urlencode

from .proxmox_admin import ProxmoxAdminError, _api, guest_arguments

_STORAGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_VOLUME = {
    "vm": r"(?:backup/vm/[1-9][0-9]{2,8}/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z|backup/vzdump-qemu-[1-9][0-9]{2,8}-[0-9_-]+\.vma(?:\.(?:zst|gz|lzo))?)",
    "container": r"(?:backup/ct/[1-9][0-9]{2,8}/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z|backup/vzdump-lxc-[1-9][0-9]{2,8}-[0-9_-]+\.tar(?:\.(?:zst|gz|lzo))?)",
}
_KINDS = {"vm": ("qemu", "qmrestore", "images"), "container": ("lxc", "vzrestore", "rootdir")}
_UPID = re.compile(
    r"UPID:(?P<node>[A-Za-z0-9][A-Za-z0-9-]{0,62}):"
    r"[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:[A-Fa-f0-9]{1,16}:"
    r"(?P<worker>qmrestore|vzrestore):(?P<vmid>[1-9][0-9]{2,8}):[A-Za-z0-9_.@!+-]{1,128}:"
)


def _guest(args):
    return guest_arguments({key: args[key] for key in ("node", "kind", "vmid")})


def restore_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) != {"node", "kind", "vmid", "storage", "volume"}:
        return False
    if not _guest(args) or not isinstance(args["storage"], str) or not _STORAGE.fullmatch(args["storage"]):
        return False
    if not isinstance(args["volume"], str) or len(args["volume"]) > 256:
        return False
    source, sep, path = args["volume"].partition(":")
    return bool(sep and _STORAGE.fullmatch(source) and re.fullmatch(_VOLUME[args["kind"]], path))


def _matching_task(args, task):
    match = _UPID.fullmatch(task) if isinstance(task, str) else None
    return bool(match and match["node"] == args["node"] and match["worker"] == _KINDS[args["kind"]][1]
                and int(match["vmid"]) == args["vmid"])


def guest_restore(args: dict, *, api=None) -> str:
    api = api or _api
    if not restore_arguments(args):
        raise ProxmoxAdminError("provide a supported storage backup and one new Proxmox guest ID")
    node, kind, vmid, storage, volume = (args[key] for key in ("node", "kind", "vmid", "storage", "volume"))
    route, _, content = _KINDS[kind]
    source = volume.split(":", 1)[0]
    items = api(f"/nodes/{node}/storage/{source}/content?content=backup")
    if type(items) is not list or not any(type(row) is dict and row.get("volid") == volume for row in items):
        raise ProxmoxAdminError("requested backup volume was not found on this node")
    stores = api(f"/nodes/{node}/storage?content={content}")
    if type(stores) is not list or not any(type(row) is dict and row.get("storage") == storage
                                        and row.get("active") == 1 and row.get("enabled", 1) == 1 for row in stores):
        raise ProxmoxAdminError("target storage is not active for this guest kind")
    available = api("/cluster/nextid?" + urlencode({"vmid": vmid}))
    if type(available) not in (str, int) or str(available) != str(vmid):
        raise ProxmoxAdminError("Proxmox did not confirm the requested guest ID is free")
    form = {"vmid": str(vmid), "force": "0", "start": "0", "storage": storage}
    if kind == "vm":
        form["archive"] = volume
    else:
        form.update(ostemplate=volume, restore="1")
    task = api(f"/nodes/{node}/{route}", submit=True, form=form)
    if not _matching_task(args, task):
        raise ProxmoxAdminError("Proxmox did not confirm the restore task; inspect before retrying")
    return json.dumps({"state": "submitted", "node": node, "kind": kind, "vmid": vmid, "task": task})


def restore_status_arguments(args: dict) -> bool:
    return bool(isinstance(args, dict) and set(args) == {"node", "kind", "vmid", "task"}
                and _guest(args) and _matching_task(args, args["task"]))


def guest_restore_status(args: dict, *, api=None) -> str:
    """Check the submitted task and the destination, not archive contents."""
    api = api or _api
    if not restore_status_arguments(args):
        raise ProxmoxAdminError("invalid guest restore task")
    node, kind, vmid, task = (args[key] for key in ("node", "kind", "vmid", "task"))
    report = api(f"/nodes/{node}/tasks/{quote(task, safe='')}/status")
    if (type(report) is not dict or report.get("upid") != task
            or report.get("status") not in ("running", "stopped")):
        raise ProxmoxAdminError("Proxmox restore task status unavailable")
    result = {"node": node, "kind": kind, "vmid": vmid}
    if report["status"] == "running":
        return json.dumps({**result, "state": "running"})
    if report.get("exitstatus") != "OK":
        return json.dumps({**result, "state": "failed" if isinstance(report.get("exitstatus"), str) else "unconfirmed"})
    route = _KINDS[kind][0]
    current = api(f"/nodes/{node}/{route}/{vmid}/status/current")
    if (type(current) is not dict or type(current.get("vmid")) is not int
            or current["vmid"] != vmid or current.get("status") != "stopped"):
        raise ProxmoxAdminError("restore task finished but stopped destination is not confirmed")
    return json.dumps({**result, "state": "restored", "guest_status": "stopped"})
