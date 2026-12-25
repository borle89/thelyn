"""Configure Proxmox's node-start order, not the guest's boot-device order."""
from __future__ import annotations

import json
import re

from .proxmox_admin import ProxmoxAdminError, _api, _guest_path, guest_arguments

_GUEST = {"node", "kind", "vmid"}
_OPTIONS = ("order", "up", "down")
_DIGEST = re.compile(r"[0-9a-f]{40}")


def startup_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or not _GUEST | {"digest"} <= args.keys():
        return False
    options = args.keys() - _GUEST - {"digest"}
    if not options or not options <= {"onboot", "startup"}:
        return False
    if not guest_arguments({key: args[key] for key in _GUEST}):
        return False
    if not isinstance(args["digest"], str) or not _DIGEST.fullmatch(args["digest"]):
        return False
    if "onboot" in args and type(args["onboot"]) is not bool:
        return False
    startup = args.get("startup")
    return startup is None or (
        type(startup) is dict and bool(startup) and startup.keys() <= set(_OPTIONS)
        and all(type(value) is int and 0 <= value <= 2147483647 for value in startup.values())
    )


def _parse_startup(value):
    if not isinstance(value, str) or not value:
        raise ValueError
    parsed = {}
    for part in value.split(","):
        key, sep, number = part.partition("=")
        if not sep:
            key, number = "order", key
        if key not in _OPTIONS or key in parsed or not re.fullmatch(r"[0-9]{1,10}", number):
            raise ValueError
        parsed[key] = int(number)
    return parsed


def startup_view(observed):
    value = observed.get("onboot", 0)
    if type(value) not in (int, bool, str) or str(value).lower() not in ("0", "1", "true", "false"):
        raise ValueError
    return {"onboot": str(value).lower() in ("1", "true"),
            "startup": _parse_startup(observed["startup"]) if "startup" in observed else None}


def guest_startup(args: dict) -> str:
    """Set onboot and/or replace startup settings (null resets to defaults)."""
    if not startup_arguments(args):
        raise ProxmoxAdminError("provide a guest, its configuration digest and startup settings")
    path = _guest_path(args) + "/config"
    form = {"digest": args["digest"]}
    if "onboot" in args:
        form["onboot"] = "1" if args["onboot"] else "0"
    if "startup" in args:
        startup = args["startup"]
        if startup is None:
            form["delete"] = "startup"
        else:
            form["startup"] = ",".join(f"{key}={startup[key]}" for key in _OPTIONS if key in startup)
    _api(path, update=True, form=form)
    observed = _api(path)
    try:
        if type(observed) is not dict or not isinstance(observed.get("digest"), str) or not _DIGEST.fullmatch(observed["digest"]):
            raise ValueError
        result = {key: args[key] for key in _GUEST}
        if "onboot" in args:
            value = observed.get("onboot", 0)
            if type(value) not in (int, bool, str) or str(value).lower() not in ("0", "1", "true", "false"):
                raise ValueError
            result["onboot"] = str(value).lower() in ("1", "true")
            if result["onboot"] != args["onboot"]:
                raise ValueError
        if "startup" in args:
            result["startup"] = _parse_startup(observed["startup"]) if "startup" in observed else None
            if result["startup"] != args["startup"]:
                raise ValueError
    except ValueError:
        raise ProxmoxAdminError("Proxmox did not confirm the configured startup settings; inspect before retrying") from None
    return json.dumps({**result, "state": "configured", "digest": observed["digest"]})
