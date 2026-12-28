"""VM and container power operations through the configured Proxmox API."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

_KINDS = {"vm": "qemu", "container": "lxc"}
_POWER_OPERATIONS = {"start", "shutdown", "reboot"}
_NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
_TASK_ID = re.compile(r"UPID:[A-Za-z0-9:_.@!-]{1,512}")
_RESPONSE_LIMIT = 1024 * 1024
_CONFIG_DIGEST = re.compile(r"[a-f0-9]{40}")
_SNAPSHOT = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")


class ProxmoxAdminError(RuntimeError):
    """Fixed error without provider credentials or response bodies."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def guest_arguments(args: dict, *, change: bool = False) -> bool:
    keys = {"node", "kind", "vmid", "action"} if change else {"node", "kind", "vmid"}
    return (
        set(args) == keys
        and isinstance(args["node"], str) and _NODE.fullmatch(args["node"]) is not None
        and isinstance(args["kind"], str) and args["kind"] in _KINDS
        and type(args["vmid"]) is int and 100 <= args["vmid"] <= 999999999
        and (not change or isinstance(args["action"], str) and args["action"] in _POWER_OPERATIONS)
    )


def task_arguments(args: dict) -> bool:
    return (
        set(args) == {"node", "task"}
        and isinstance(args["node"], str) and _NODE.fullmatch(args["node"]) is not None
        and isinstance(args["task"], str) and _TASK_ID.fullmatch(args["task"]) is not None
    )


def _api(path: str, *, submit: bool = False, form: dict[str, str] | None = None, update: bool = False, delete: bool = False):
    from .credentials import resolve_token
    from .proxmox import ProxmoxError, _configuration, _https_context

    url, reference, ca_file = _configuration(include_ca=True)
    try:
        context = _https_context(ca_file)
    except ProxmoxError:
        raise ProxmoxAdminError("Proxmox CA file unavailable or invalid") from None
    credential = resolve_token(reference)
    request = urllib.request.Request(
        url + "/api2/json" + path,
        headers={"Authorization": "PVEAPIToken=" + credential, "Accept": "application/json"},
        data=urlencode(form or {}).encode() if submit or update else None,
        method="DELETE" if delete else "PUT" if update else "POST" if submit else "GET",
    )
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(request, timeout=10) as response:
            payload = response.read(_RESPONSE_LIMIT + 1)
    except (OSError, urllib.error.URLError, TimeoutError):
        if submit or update or delete:
            raise ProxmoxAdminError("Proxmox did not confirm the submission; check guest status before retrying") from None
        raise ProxmoxAdminError("Proxmox request failed") from None
    try:
        if len(payload) > _RESPONSE_LIMIT:
            raise ValueError
        return json.loads(payload)["data"]
    except (ValueError, KeyError, TypeError):
        raise ProxmoxAdminError("Proxmox response invalid") from None


def _guest_path(args: dict) -> str:
    return f"/nodes/{args['node']}/{_KINDS[args['kind']]}/{args['vmid']}"


def guest_status(args: dict, *, api=None) -> str:
    api = api or _api
    if not guest_arguments(args):
        raise ProxmoxAdminError("invalid guest")
    data = api(_guest_path(args) + "/status/current")
    if type(data) is not dict or not isinstance(data.get("status"), str):
        raise ProxmoxAdminError("Proxmox guest status unavailable")
    return json.dumps({**args, "status": data["status"]})


def guest_power(args: dict, *, api=None) -> str:
    api = api or _api
    if not guest_arguments(args, change=True):
        raise ProxmoxAdminError("invalid guest action")
    task = api(_guest_path(args) + "/status/" + args["action"], submit=True)
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        raise ProxmoxAdminError("Proxmox did not return a confirmed task reference")
    return json.dumps({"state": "submitted", "node": args["node"], "task": task})


def task_status(args: dict, *, api=None) -> str:
    api = api or _api
    if not task_arguments(args):
        raise ProxmoxAdminError("invalid task")
    item = api(f"/nodes/{args['node']}/tasks/{quote(args['task'], safe='')}/status")
    if type(item) is not dict or not isinstance(item.get("status"), str):
        raise ProxmoxAdminError("Proxmox task status unavailable")
    return json.dumps({key: item[key] for key in ("status", "exitstatus") if isinstance(item.get(key), str)})

def snapshot_arguments(args: dict) -> bool:
    if set(args) != {"node", "kind", "vmid", "snapshot"}:
        return False
    name = args["snapshot"]
    return (isinstance(name, str) and _SNAPSHOT.fullmatch(name) is not None
            and name.lower() != "current"
            and guest_arguments({key: args[key] for key in ("node", "kind", "vmid")}))


def snapshots(args: dict) -> str:
    if not guest_arguments(args):
        raise ProxmoxAdminError("invalid guest")
    items = _api(_guest_path(args) + "/snapshot")
    if not isinstance(items, list):
        raise ProxmoxAdminError("Proxmox snapshot listing unavailable")
    return json.dumps([
        {key: item[key] for key in ("name", "parent", "snaptime") if key in item}
        for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)
        and item["name"] != "current"
    ])


def snapshot_create(args: dict, *, api=None) -> str:
    api = api or _api
    if not snapshot_arguments(args):
        raise ProxmoxAdminError("invalid snapshot request")
    task = api(_guest_path(args) + "/snapshot", submit=True, form={"snapname": args["snapshot"]})
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        raise ProxmoxAdminError("Proxmox did not return a confirmed snapshot task")
    return json.dumps({"state": "submitted", "node": args["node"], "task": task,
                       "snapshot": args["snapshot"]})

def snapshot_rollback(args: dict, *, api=None) -> str:
    api = api or _api
    if not snapshot_arguments(args):
        raise ProxmoxAdminError("invalid snapshot request")
    path = _guest_path(args) + "/snapshot/" + quote(args["snapshot"], safe="") + "/rollback"
    task = api(path, submit=True)
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        raise ProxmoxAdminError("Proxmox did not return a confirmed rollback task")
    return json.dumps({"state": "submitted", "node": args["node"], "task": task,
                       "snapshot": args["snapshot"]})


def node_arguments(args: dict) -> bool:
    return set(args) == {"node"} and isinstance(args["node"], str) and _NODE.fullmatch(args["node"]) is not None


def _inventory(path, keys):
    rows = _api(path)
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise ProxmoxAdminError("Proxmox inventory unavailable")
    return json.dumps([{key: item[key] for key in keys if key in item} for item in rows])


def list_nodes(_args: dict) -> str:
    return _inventory("/nodes", ("node", "status", "online", "uptime"))


def node_storage(args: dict) -> str:
    if not node_arguments(args):
        raise ProxmoxAdminError("invalid node")
    return _inventory("/nodes/" + args["node"] + "/storage",
                      ("storage", "type", "content", "enabled", "active", "shared", "total", "used", "avail"))


def node_networks(args: dict) -> str:
    if not node_arguments(args):
        raise ProxmoxAdminError("invalid node")
    return _inventory("/nodes/" + args["node"] + "/network", ("iface", "type", "active", "autostart", "mtu"))

def _configuration_arguments(args):
    guest_fields = {"node", "kind", "vmid"}
    if not guest_fields | {"digest"} <= args.keys() <= guest_fields | {"digest", "cores", "memory"}:
        return False
    if not {"cores", "memory"} & args.keys():
        return False
    return (guest_arguments({key: args[key] for key in guest_fields})
            and isinstance(args["digest"], str) and _CONFIG_DIGEST.fullmatch(args["digest"]) is not None
            and all(type(args[key]) is int and args[key] > 0 for key in ("cores", "memory") if key in args))


def guest_config(args, *, api=None):
    api = api or _api
    if not guest_arguments(args):
        raise ProxmoxAdminError("invalid guest")
    item = api(_guest_path(args) + "/config")
    if not isinstance(item, dict) or not isinstance(item.get("digest"), str):
        raise ProxmoxAdminError("Proxmox guest configuration unavailable")
    from .proxmox_guest_startup import startup_view

    result = {key: item[key] for key in ("name", "hostname", "digest", "cores", "memory") if key in item}
    try:
        result.update(startup_view(item))
    except ValueError:
        pass  # Keep the original read useful when provider startup data is unavailable.
    return json.dumps(result)


def guest_resources(args):
    if not _configuration_arguments(args):
        raise ProxmoxAdminError("provide the guest configuration digest and the intended CPU or memory")
    path = _guest_path(args) + "/config"
    values = {key: args[key] for key in ("cores", "memory") if key in args}
    _api(path, update=True, form={"digest": args["digest"], **{key: str(value) for key, value in values.items()}})
    item = _api(path)
    if not isinstance(item, dict) or any(str(item.get(key)) != str(value) for key, value in values.items()):
        raise ProxmoxAdminError("Proxmox configuration write not confirmed by readback")
    # Proxmox may stage changes for a running guest. Do not claim active capacity.
    return json.dumps({"state": "configured", **values, "digest": item.get("digest")})


_CLONE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def clone_arguments(args: dict, *, check: bool = False) -> bool:
    base = {"node", "kind", "vmid", "newid", "name"}
    if set(args) != base | ({"task"} if check else {"storage"}):
        return False
    if not guest_arguments({key: args[key] for key in ("node", "kind", "vmid")}):
        return False
    if (type(args["newid"]) is not int or not 100 <= args["newid"] <= 999999999
            or args["newid"] == args["vmid"] or not isinstance(args["name"], str)
            or not _CLONE_NAME.fullmatch(args["name"])):
        return False
    if check:
        return _clone_task_matches(args, args["task"])
    return isinstance(args["storage"], str) and _CLONE_NAME.fullmatch(args["storage"]) is not None


def _clone_task_matches(args, task):
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        return False
    parts = task.split(":")
    expected = "qmclone" if args["kind"] == "vm" else "vzclone"
    return len(parts) >= 8 and parts[1] == args["node"] and parts[5:7] == [expected, str(args["vmid"])]


def guest_clone(args: dict, *, api=None) -> str:
    api = api or _api
    if not clone_arguments(args):
        raise ProxmoxAdminError("provide a distinct guest ID, guest name and storage")
    name_field = "name" if args["kind"] == "vm" else "hostname"
    form = {"newid": str(args["newid"]), "full": "1", "storage": args["storage"], name_field: args["name"]}
    # Proxmox owns the destination allocation lock and refuses an already used ID.
    task = api(_guest_path(args) + "/clone", submit=True, form=form)
    if not _clone_task_matches(args, task):
        raise ProxmoxAdminError("Proxmox clone task did not match the selected source")
    return json.dumps({"state": "submitted", "task": task, "node": args["node"], "newid": args["newid"]})


def guest_clone_check(args: dict, *, api=None) -> str:
    api = api or _api
    if not clone_arguments(args, check=True):
        raise ProxmoxAdminError("clone task does not match the selected source")
    task = json.loads(task_status({"node": args["node"], "task": args["task"]}, api=api))
    status = task.get("status")
    if status != "stopped":
        return json.dumps({"state": "pending", "task_status": status})
    if task.get("exitstatus") != "OK":
        return json.dumps({"state": "failed", "task_status": status, "exitstatus": task.get("exitstatus")})
    guest = {"node": args["node"], "kind": args["kind"], "vmid": args["newid"]}
    current = api(_guest_path(guest) + "/config")
    name_field = "name" if args["kind"] == "vm" else "hostname"
    runtime = json.loads(guest_status(guest, api=api))
    if (not isinstance(current, dict) or current.get(name_field) != args["name"]
            or current.get("lock") in {"clone", "create"} or runtime["status"] != "stopped"):
        return json.dumps({"state": "not_verified", "newid": args["newid"]})
    return json.dumps({"state": "verified", "newid": args["newid"], "name": args["name"], "status": runtime["status"]})


def guest_usage(args: dict) -> str:
    """Read the fixed provider status endpoint; do not infer missing measurements."""
    import math

    if not guest_arguments(args):
        raise ProxmoxAdminError("invalid guest")
    item = _api(_guest_path(args) + "/status/current")
    if type(item) is not dict or item.get("status") not in ("running", "stopped", "paused"):
        raise ProxmoxAdminError("Proxmox guest usage unavailable")
    usage = {**args, "status": item["status"]}
    cpu = item.get("cpu")
    if ((type(cpu) is int and cpu >= 0)
            or (type(cpu) is float and math.isfinite(cpu) and cpu >= 0)):
        usage["cpu_fraction"] = cpu
    for raw, name in (("cpus", "cpu_count"), ("mem", "memory_used_bytes"),
                      ("maxmem", "memory_limit_bytes"), ("disk", "disk_used_bytes"),
                      ("maxdisk", "disk_capacity_bytes"), ("uptime", "uptime_seconds"),
                      ("netin", "network_received_bytes"), ("netout", "network_sent_bytes")):
        value = item.get(raw)
        if type(value) is int and value >= 0:
            usage[name] = value
    return json.dumps(usage)


def migration_arguments(args: dict) -> bool:
    return (isinstance(args, dict) and set(args) == {"node", "kind", "vmid", "destination_node"}
            and guest_arguments({key: args[key] for key in ("node", "kind", "vmid")})
            and isinstance(args["destination_node"], str) and _NODE.fullmatch(args["destination_node"]) is not None
            and args["destination_node"] != args["node"])


def guest_migrate(args: dict, *, api=None) -> str:
    api = api or _api
    if not migration_arguments(args):
        raise ProxmoxAdminError("invalid guest migration")
    task = api(_guest_path(args) + "/migrate", submit=True, form={"target": args["destination_node"]})
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        raise ProxmoxAdminError("Proxmox did not return a confirmed migration task")
    return json.dumps({"state": "submitted", "node": args["node"], "task": task})


def guest_delete(args: dict, *, api=None) -> str:
    api = api or _api
    if not isinstance(args, dict) or not guest_arguments(args):
        raise ProxmoxAdminError("invalid guest")
    task = api(_guest_path(args), delete=True)
    if not isinstance(task, str) or not _TASK_ID.fullmatch(task):
        raise ProxmoxAdminError("Proxmox did not return a confirmed deletion task")
    return json.dumps({"state": "submitted", "node": args["node"], "task": task})
