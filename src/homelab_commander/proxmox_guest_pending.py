"""List pending configuration property names without returning their contents."""
import json
import re

from .proxmox_admin import ProxmoxAdminError, _api, _guest_path, guest_arguments

_PROPERTY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def guest_pending(args: dict) -> str:
    if not isinstance(args, dict) or not guest_arguments(args):
        raise ProxmoxAdminError("provide an exact Proxmox guest")
    observed = _api(_guest_path(args) + "/pending")
    if type(observed) is not list:
        raise ProxmoxAdminError("invalid Proxmox pending configuration response")
    pending = {}
    seen = set()
    for entry in observed:
        if type(entry) is not dict:
            raise ProxmoxAdminError("invalid Proxmox pending configuration entry")
        name, deletion = entry.get("key"), entry.get("delete", 0)
        if (not isinstance(name, str) or not _PROPERTY.fullmatch(name) or name in seen
                or type(deletion) is not int or deletion not in (0, 1, 2)):
            raise ProxmoxAdminError("invalid Proxmox pending configuration entry")
        seen.add(name)
        if deletion:
            pending[name] = "force_delete" if deletion == 2 else "delete"
        elif "pending" in entry:
            pending[name] = "change" if "value" in entry else "add"
    return json.dumps({**args, "pending": [
        {"property": key, "change": pending[key]} for key in sorted(pending)
    ]})
