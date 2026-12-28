"""Tool registry. The registry is the single source of available tools."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from . import error_catalog
from . import __version__, package_files, proxmox_admin, proxmox_guest_backup, proxmox_guest_id, proxmox_guest_pending, proxmox_guest_rename, proxmox_guest_restore, proxmox_guest_startup, proxmox_qemu_pause, proxmox_storage_content


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], str]
    read_only: bool = True
    # Set only for future consent-requiring (non-read-only) tools; see docs/WEB-OPERATIONS.md.
    approval_class: str | None = None
    validate_arguments: Callable[[dict[str, Any]], bool] | None = None
    operation_descriptors: tuple[tuple[str, str, str, dict[str, Any]], ...] = ()


def _info(_args: dict[str, Any]) -> str:
    return f"homelab-commander {__version__} (core)"


_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}


def _validate_guest_args(args: dict[str, Any]) -> bool:
    return set(args) == {"kind"} and args["kind"] in ("vm", "container")


def _list_proxmox_guests(args: dict[str, Any]) -> str:
    from .proxmox import list_guests
    return list_guests(args["kind"])


_GUEST_FIELDS = {
    "node": {"type": "string"},
    "kind": {"type": "string", "enum": ["vm", "container"]},
    "vmid": {"type": "integer", "minimum": 100, "maximum": 999999999},
}


def _schema(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


REGISTRY: dict[str, Tool] = {
    t.name: t
    for t in (
        Tool(
            name="commander_owned_files",
            description="List installed Thelyn package files and check their recorded hashes.",
            input_schema=_NO_ARGS,
            handler=lambda _args: json.dumps(package_files.inventory()),
        ),
        Tool(
            name="commander_error_lookup",
            description="Look up a Thelyn error identifier and localized operator guidance. Read-only, no infrastructure access.",
            input_schema=error_catalog.LOOKUP_SCHEMA,
            handler=error_catalog.lookup_operation,
            validate_arguments=error_catalog.valid_lookup,
        ),
        Tool(
            name="commander_info",
            description="Return the Thelyn core version. Read-only, touches no infrastructure.",
            input_schema=_NO_ARGS,
            handler=_info,
        ),
        Tool(
            name="proxmox_list_guests",
            description="List configured Proxmox VMs or containers. Read-only; target and token file come from server configuration. No mutation operations are available.",
            input_schema={
                "type": "object",
                "properties": {"kind": {"type": "string", "enum": ["vm", "container"]}},
                "required": ["kind"],
                "additionalProperties": False,
            },
            handler=_list_proxmox_guests,
            validate_arguments=_validate_guest_args,
        ),
        Tool(
            name="proxmox_guest_usage",
            description="Read current CPU, memory, disk, network counters and uptime for one Proxmox guest. Absent metrics are omitted.",
            input_schema=_schema(_GUEST_FIELDS),
            handler=proxmox_admin.guest_usage,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_guest_status",
            description="Read the current state of one Proxmox VM or container.",
            input_schema=_schema(_GUEST_FIELDS),
            handler=proxmox_admin.guest_status,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_guest_power",
            description="Submit start, graceful shutdown, or reboot for one Proxmox guest. Returns a task, not a finished result.",
            input_schema=_schema({**_GUEST_FIELDS, "action": {"type": "string", "enum": ["start", "shutdown", "reboot"]}}),
            handler=proxmox_admin.guest_power,
            read_only=False,
            validate_arguments=lambda args: proxmox_admin.guest_arguments(args, change=True),
        ),
        Tool(
            name="proxmox_guest_migrate",
            description="Submit a guest migration to another Proxmox node; check the returned task.",
            input_schema=_schema({**_GUEST_FIELDS, "destination_node": {"type": "string"}}),
            handler=proxmox_admin.guest_migrate, read_only=False,
            validate_arguments=proxmox_admin.migration_arguments,
        ),
        Tool(
            name="proxmox_guest_delete",
            description="Submit deletion of a Proxmox guest; check the returned task.",
            input_schema=_schema(_GUEST_FIELDS),
            handler=proxmox_admin.guest_delete, read_only=False,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_list_snapshots",
            description="List snapshots of one Proxmox VM or container.",
            input_schema=_schema(_GUEST_FIELDS),
            handler=proxmox_admin.snapshots,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_create_snapshot",
            description="Start a Proxmox snapshot task for one VM or container. Check the returned task before assuming completion.",
            input_schema=_schema({**_GUEST_FIELDS, "snapshot": {"type": "string"}}),
            handler=proxmox_admin.snapshot_create,
            read_only=False,
            validate_arguments=proxmox_admin.snapshot_arguments,
        ),
        Tool(
            name="proxmox_rollback_snapshot",
            description="Roll back a Proxmox guest to a named snapshot. Changes after the snapshot can be lost. Check the returned task.",
            input_schema=_schema({**_GUEST_FIELDS, "snapshot": {"type": "string"}}),
            handler=proxmox_admin.snapshot_rollback,
            read_only=False,
            validate_arguments=proxmox_admin.snapshot_arguments,
        ),
        Tool(name="proxmox_list_nodes", description="List Proxmox nodes and their status.",
             input_schema=_NO_ARGS, handler=proxmox_admin.list_nodes),
        Tool(name="proxmox_list_node_storage", description="List storage status and capacity on a Proxmox node.",
             input_schema=_schema({"node": {"type": "string"}}),
             handler=proxmox_admin.node_storage, validate_arguments=proxmox_admin.node_arguments),
        Tool(
            name="proxmox_storage_content",
            description="List volume IDs and metadata on one Proxmox storage. Optional content or guest filter.",
            input_schema={"type": "object", "required": ["node", "storage"], "additionalProperties": False,
                          "properties": {"node": {"type": "string"}, "storage": {"type": "string"},
                                         "content": {"type": "string", "enum": sorted(proxmox_storage_content._CONTENT)},
                                         "vmid": {"type": "integer", "minimum": 100, "maximum": 999999999}}},
            handler=proxmox_storage_content.storage_content,
            validate_arguments=proxmox_storage_content.storage_content_arguments,
        ),
        Tool(name="proxmox_list_node_networks", description="List network interfaces and state on a Proxmox node.",
             input_schema=_schema({"node": {"type": "string"}}),
             handler=proxmox_admin.node_networks, validate_arguments=proxmox_admin.node_arguments),
        Tool(
            name="proxmox_guest_config",
            description="Read CPU, memory and the configuration digest of one Proxmox guest.",
            input_schema=_schema(_GUEST_FIELDS), handler=proxmox_admin.guest_config,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_guest_resources",
            description="Set CPU cores or memory in Proxmox guest configuration. Changes may be pending until restart.",
            input_schema={"type": "object", "properties": {**_GUEST_FIELDS, "digest": {"type": "string"},
                          "cores": {"type": "integer", "minimum": 1},
                          "memory": {"type": "integer", "minimum": 1, "description": "MiB"}},
                          "required": [*_GUEST_FIELDS, "digest"], "additionalProperties": False},
            handler=proxmox_admin.guest_resources, read_only=False,
            validate_arguments=proxmox_admin._configuration_arguments,
        ),
        Tool(
            name="proxmox_clone_guest",
            description="Submit a same-node full clone into a distinct new guest ID on selected storage.",
            input_schema=_schema({**_GUEST_FIELDS, "newid": {"type": "integer"},
                                  "name": {"type": "string"}, "storage": {"type": "string"}}),
            handler=proxmox_admin.guest_clone, read_only=False,
            validate_arguments=proxmox_admin.clone_arguments,
        ),
        Tool(
            name="proxmox_verify_clone",
            description="Check clone task result and verify the stopped destination guest and name.",
            input_schema=_schema({**_GUEST_FIELDS, "newid": {"type": "integer"},
                                  "name": {"type": "string"}, "task": {"type": "string"}}),
            handler=proxmox_admin.guest_clone_check,
            validate_arguments=lambda args: proxmox_admin.clone_arguments(args, check=True),
        ),
        Tool(
            name="proxmox_guest_backup",
            description="Submit a snapshot backup of one Proxmox guest to existing storage without pruning.",
            input_schema=_schema({**_GUEST_FIELDS, "storage": {"type": "string"}}),
            handler=proxmox_guest_backup.guest_backup, read_only=False,
            validate_arguments=proxmox_guest_backup.backup_arguments,
        ),
        Tool(
            name="proxmox_guest_restore",
            description="Restore a selected Proxmox backup into a new guest ID without overwriting or starting an existing guest.",
            input_schema=_schema({**_GUEST_FIELDS, "storage": {"type": "string"}, "volume": {"type": "string"}}),
            handler=proxmox_guest_restore.guest_restore, read_only=False,
            validate_arguments=proxmox_guest_restore.restore_arguments,
        ),
        Tool(
            name="proxmox_restore_status",
            description="Read the submitted restore task and verify the stopped destination guest, not the archive contents.",
            input_schema=_schema({**_GUEST_FIELDS, "task": {"type": "string"}}),
            handler=proxmox_guest_restore.guest_restore_status,
            validate_arguments=proxmox_guest_restore.restore_status_arguments,
        ),
        Tool(
            name="proxmox_guest_id",
            description="Suggest or check a Proxmox guest ID without reserving it.",
            input_schema={"type": "object", "properties": {"vmid": {"type": "integer", "minimum": 100,
                                                                  "maximum": 999999999}},
                          "additionalProperties": False},
            handler=proxmox_guest_id.guest_id,
            validate_arguments=proxmox_guest_id.guest_id_arguments,
        ),
        Tool(
            name="proxmox_guest_pending",
            description="List pending configuration property names and change types for one Proxmox guest.",
            input_schema=_schema(_GUEST_FIELDS),
            handler=proxmox_guest_pending.guest_pending,
            validate_arguments=proxmox_admin.guest_arguments,
        ),
        Tool(
            name="proxmox_guest_startup",
            description="Set start-on-node-boot or startup order/delays for one guest using its configuration digest.",
            input_schema={"type": "object", "required": [*_GUEST_FIELDS, "digest"], "additionalProperties": False,
                          "properties": {**_GUEST_FIELDS, "digest": {"type": "string"},
                                         "onboot": {"type": "boolean"},
                                         "startup": {"type": ["object", "null"], "additionalProperties": False,
                                                     "properties": {key: {"type": "integer", "minimum": 0}
                                                                    for key in ("order", "up", "down")}}}},
            handler=proxmox_guest_startup.guest_startup, read_only=False,
            validate_arguments=proxmox_guest_startup.startup_arguments,
        ),
        Tool(
            name="proxmox_guest_rename",
            description="Change the configured name of one Proxmox guest using its configuration digest.",
            input_schema=_schema({**_GUEST_FIELDS, "digest": {"type": "string"}, "name": {"type": "string"}}),
            handler=proxmox_guest_rename.guest_rename, read_only=False,
            validate_arguments=proxmox_guest_rename.rename_arguments,
        ),
        Tool(
            name="proxmox_qemu_pause",
            description="Suspend a running QEMU VM in memory or resume a suspended VM. Returns a submitted task.",
            input_schema=_schema({"node": {"type": "string"}, "vmid": _GUEST_FIELDS["vmid"],
                                  "action": {"type": "string", "enum": ["suspend", "resume"]}}),
            handler=proxmox_qemu_pause.qemu_pause, read_only=False,
            validate_arguments=proxmox_qemu_pause.qemu_pause_arguments,
        ),
        Tool(
            name="proxmox_task_status",
            description="Read the outcome of a Proxmox task returned by a previous operation.",
            input_schema=_schema({"node": {"type": "string"}, "task": {"type": "string"}}),
            handler=proxmox_admin.task_status,
            validate_arguments=proxmox_admin.task_arguments,
        ),
    )
}
