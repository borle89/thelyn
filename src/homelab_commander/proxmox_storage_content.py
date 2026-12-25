"""Read-only inventory of volumes on an exact Proxmox node and storage."""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode

from .proxmox_admin import ProxmoxAdminError, _api

_NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
_STORAGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_CONTENT = {"backup", "images", "iso", "rootdir", "snippets", "vztmpl", "import"}
_MAX_ITEMS = 1000


def storage_content_arguments(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) - {"node", "storage", "content", "vmid"}:
        return False
    node, storage = args.get("node"), args.get("storage")
    return bool(isinstance(node, str) and _NODE.fullmatch(node)
                and isinstance(storage, str) and _STORAGE.fullmatch(storage)
                and ("content" not in args or isinstance(args["content"], str) and args["content"] in _CONTENT)
                and ("vmid" not in args or type(args["vmid"]) is int and 100 <= args["vmid"] <= 999999999))


def storage_content(args: dict) -> str:
    if not storage_content_arguments(args):
        raise ProxmoxAdminError("invalid storage inventory selector")
    node, storage = args["node"], args["storage"]
    query = urlencode({key: args[key] for key in ("content", "vmid") if key in args})
    response = _api(f"/nodes/{node}/storage/{storage}/content" + ("?" + query if query else ""))
    if type(response) is not list:
        raise ProxmoxAdminError("Proxmox storage inventory unavailable")
    items = []
    for row in response[:_MAX_ITEMS]:
        volume = row.get("volid") if type(row) is dict else None
        if (not isinstance(volume, str) or not volume.startswith(storage + ":")
                or not volume[len(storage) + 1:] or len(volume) > 1024
                or any(not ch.isprintable() for ch in volume)):
            raise ProxmoxAdminError("Proxmox returned an invalid storage volume")
        item = {"volid": volume}
        for key in ("content", "format"):
            value = row.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", value):
                item[key] = value
        for key in ("size", "approximate-size", "used", "ctime", "vmid"):
            value = row.get(key)
            if type(value) is int and value >= 0:
                item[key] = value
        protected = row.get("protected")
        if type(protected) in (bool, int) and protected in (0, 1):
            item["protected"] = bool(protected)
        items.append(item)
    return json.dumps({"node": node, "storage": storage, "items": items,
                       "truncated": len(response) > _MAX_ITEMS})
