"""Rename one guest through Proxmox's digest-checked configuration update."""
from __future__ import annotations

import json
import re

from .proxmox_admin import ProxmoxAdminError, _api, _guest_path, guest_arguments

_DIGEST = re.compile(r"[0-9a-f]{40}")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def rename_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) != {"node", "kind", "vmid", "digest", "name"}:
        return False
    name, digest = args["name"], args["digest"]
    return (guest_arguments({key: args[key] for key in ("node", "kind", "vmid")})
            and isinstance(digest, str) and _DIGEST.fullmatch(digest) is not None
            and isinstance(name, str) and 1 <= len(name) <= 253
            and all(_LABEL.fullmatch(label) for label in name.split(".")))


def guest_rename(args: dict) -> str:
    """Update configured display name/hostname, not the live in-guest hostname."""
    if not rename_arguments(args):
        raise ProxmoxAdminError("provide a guest, its configuration digest and a valid name")
    path = _guest_path(args) + "/config"
    field = "name" if args["kind"] == "vm" else "hostname"
    _api(path, update=True, form={"digest": args["digest"], field: args["name"]})
    observed = _api(path)
    digest = observed.get("digest") if type(observed) is dict else None
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest) or observed.get(field) != args["name"]:
        raise ProxmoxAdminError("Proxmox did not confirm the configured name; inspect before retrying")
    return json.dumps({"state": "configured", "node": args["node"], "kind": args["kind"],
                       "vmid": args["vmid"], field: args["name"], "digest": digest})
