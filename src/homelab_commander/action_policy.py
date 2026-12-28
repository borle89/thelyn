"""Central action-policy foundation, independent of transport and identity admission.

This is the semantic decision model. Call it after resolving an authorized
operation, before invoking its provider. It does not replace v1 identity
admission, grant consumption or trusted caller identification.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Mapping


# Stable canonical ids: categories describe purpose, never the provider or host.
CATEGORIES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "system-services": ("service.start", "service.stop", "service.restart",
                        "service.enable", "service.disable", "system.reboot",
                        "system.shutdown", "process.manage"),
    "files-storage": ("file.create", "file.change", "file.move", "file.delete",
                      "file.permissions", "storage.mount", "storage.format"),
    "containers": ("container.create", "container.start", "container.stop",
                   "container.restart", "container.update", "container.remove",
                   "container.change", "container.image", "container.volume"),
    "virtualization": ("guest.create", "guest.start", "guest.stop",
                       "guest.change", "guest.migrate", "guest.delete",
                       "guest.snapshot"),
    "updates-packages": ("package.install", "package.update", "package.remove",
                         "package.sources"),
    "network": ("network.interface", "network.address", "network.routing",
                "network.dns", "network.firewall", "network.change"),
    "backup-recovery": ("backup.create", "backup.restore", "backup.delete"),
    "users-permissions": ("account.manage", "group.manage", "credential.manage",
                          "rights.manage", "sudo.execute"),
    "external-interfaces": ("external.api", "external.mcp"),
    "shell-scripts": ("shell.command", "shell.script"),
})
ACTIONS = frozenset(a for values in CATEGORIES.values() for a in values)


class Decision(str, Enum):
    WITHOUT_ASKING = "without_asking"
    ASK_FIRST = "ask_first"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True)
class Preference:
    ask: bool = True
    forbidden: bool = False

    def __post_init__(self):
        if type(self.ask) is not bool or type(self.forbidden) is not bool:
            raise ValueError("policy preferences must be boolean")

    @property
    def decision(self) -> Decision:
        if self.forbidden:
            return Decision.FORBIDDEN
        return Decision.ASK_FIRST if self.ask else Decision.WITHOUT_ASKING


@dataclass(frozen=True)
class ActionPolicy:
    preferences: Mapping[str, Preference] = field(default_factory=dict)

    def __post_init__(self):
        if any(k not in ACTIONS or not isinstance(v, Preference)
               for k, v in self.preferences.items()):
            raise ValueError("unknown action or invalid preference")
        object.__setattr__(self, "preferences", MappingProxyType(dict(self.preferences)))

    def preference(self, action: str) -> Preference:
        if action not in ACTIONS:
            raise ValueError("unknown canonical action")
        return self.preferences.get(action, Preference())

    def with_action(self, action: str, *, ask: bool | None = None,
                    forbidden: bool | None = None) -> ActionPolicy:
        current = self.preference(action)
        value = replace(current, ask=current.ask if ask is None else ask,
                        forbidden=current.forbidden if forbidden is None else forbidden)
        return ActionPolicy({**self.preferences, action: value})

    def with_category(self, category: str, *, ask: bool | None = None,
                      forbidden: bool | None = None) -> ActionPolicy:
        result = self
        for action in CATEGORIES[category]:
            result = result.with_action(action, ask=ask, forbidden=forbidden)
        return result

    def category_state(self, category: str) -> dict[str, str]:
        prefs = [self.preference(action) for action in CATEGORIES[category]]
        effective = [p.decision for p in prefs]
        decisions = set(effective)
        approval = (next(iter(decisions)).value
                    if len(decisions) == 1 and Decision.FORBIDDEN not in decisions
                    else "custom")
        return {"approval": approval,
                "forbidden": ("all" if all(p.forbidden for p in prefs)
                              else "some" if any(p.forbidden for p in prefs) else "none")}

    def decide(self, actions: tuple[str, ...], *, operator_confirmed: bool = False,
               approval_pause: bool = False, one_off_approved: bool = False) -> Decision:
        """Trusted server flags only. Never copy these from external parameters.

        Empty actions represent reads/internal application operation approval
        scope, not permission to access them. Authentication and authorization are outside this model.
        """
        decisions = [self.preference(action).decision for action in actions]
        if Decision.FORBIDDEN in decisions:
            return Decision.FORBIDDEN
        if Decision.ASK_FIRST in decisions and not (
            operator_confirmed or approval_pause or one_off_approved
        ):
            return Decision.ASK_FIRST
        return Decision.WITHOUT_ASKING

    def to_json(self) -> dict:
        return {"version": 1, "actions": {k: {"ask": v.ask, "forbidden": v.forbidden}
                                           for k, v in sorted(self.preferences.items())}}

    @classmethod
    def from_json(cls, data: object) -> ActionPolicy:
        if (not isinstance(data, dict) or set(data) != {"version", "actions"}
                or type(data["version"]) is not int or data["version"] != 1
                or not isinstance(data["actions"], dict)):
            raise ValueError("invalid action policy")
        prefs = {}
        for key, value in data["actions"].items():
            if not isinstance(value, dict) or set(value) != {"ask", "forbidden"}:
                raise ValueError("invalid action preference")
            prefs[key] = Preference(**value)
        return cls(prefs)


# Explicit mappings of structured operations. Do not infer generic operations
# from their spelling or treat raw command names as a semantic allowlist.
_KNOWN = {
    "core.commander_linux_service_start": "service.start",
    "core.commander_linux_service_stop": "service.stop",
    "core.commander_linux_service_restart": "service.restart",
    "core.commander_linux_package_install": "package.install",
    "core.commander_linux_package_update": "package.update",
    "core.commander_linux_package_remove": "package.remove",
    "core.commander_linux_package_sources": "package.sources",
    "core.commander_linux_account_manage": "account.manage",
    "core.commander_linux_group_manage": "group.manage",
    "core.commander_linux_rights_manage": "rights.manage",
    "core.commander_linux_network_interface": "network.interface",
    "core.commander_linux_network_address": "network.address",
    "core.commander_linux_network_routing": "network.routing",
    "core.commander_linux_network_dns": "network.dns",
    "core.commander_linux_network_firewall": "network.firewall",
    "core.commander_linux_storage_mount": "storage.mount",
    "core.commander_linux_storage_format": "storage.format",
    "core.commander_linux_backup_delete": "backup.delete",
    "core.commander_linux_shell_script": "shell.script",
    "core.commander_linux_service_enable": "service.enable",
    "core.commander_linux_service_disable": "service.disable",
    "core.commander_linux_system_reboot": "system.reboot",
    "core.commander_linux_system_shutdown": "system.shutdown",
    "core.commander_linux_process_manage": "process.manage",
    "core.commander_linux_file_create_directory": "file.create",
    "core.commander_linux_file_move": "file.move",
    "core.commander_linux_file_delete": "file.delete",
    "core.commander_linux_file_permissions": "file.permissions",
    "proxmox.proxmox_guest_migrate": "guest.migrate",
    "proxmox.proxmox_guest_delete": "guest.delete",
    "proxmox.proxmox_guest_resources": "guest.change",
    "proxmox.proxmox_clone_guest": "guest.create",
    "proxmox.proxmox_guest_rename": "guest.change",
    "proxmox.proxmox_rollback_snapshot": "guest.snapshot",
    "proxmox.proxmox_qemu_pause": "guest.change",
    "proxmox.proxmox_guest_restore": "backup.restore",
    "proxmox.proxmox_guest_backup": "backup.create",
    "proxmox.proxmox_create_snapshot": "guest.snapshot",
    "proxmox.proxmox_guest_startup": "guest.change",
    "docker.docker_start_container": "container.start",
    "docker.docker_stop_container": "container.stop",
    "docker.docker_pause_container": "container.change",
    "docker.docker_unpause_container": "container.change",
    "docker.docker_restart_container": "container.restart",
    "docker.docker_exec_container": "shell.command",
    "docker.docker_rename_container": "container.change",
    "docker.docker_create_network": "network.change",
    "docker.docker_update_container_resources": "container.change",
    "docker.docker_change_network": "network.change",
    "docker.docker_create_volume": "container.volume",
    "docker.docker_tag_image": "container.image",
    "docker.docker_remove_image": "container.image",
    "docker.docker_remove_network": "network.change",
    "docker.docker_remove_volume": "container.volume",
    "docker.docker_pull_image": "container.image",
    "docker.docker_create_container": "container.create",
    "compose.compose_apply_stack": "container.update",
    "compose.compose_update_service": "container.update",
    "compose.compose_remove_stack": "container.remove",
    "compose.compose_restart_service": "container.restart",
    "docker.docker_remove_container": "container.remove",
    "ssh.prepare": "credential.manage",
    "ssh.revoke": "credential.manage",
    "host-agent.guest_exec": "shell.command",
    "host-agent.host_exec": "shell.command",
    "host-agent.file_write": "file.change",
    "host-agent.update": "package.update",
    "host-agent.package_job": "package.update",
}
# These are local platform writes or read-only observations, despite their
# registered write route. External clients' platform permissions remain separate.
_NO_APPROVAL = frozenset({"self-update.submit", "host-agent.install_command",
                          "host-agent.observation_start", "release-check.refresh"})


def classify(binding, parameters: Mapping[str, object] | None = None) -> tuple[str, ...]:
    """Resolve actions from trusted Binding metadata, not client hints.

    Unknown external writes are generic API/MCP actions. An explicit sudo
    invocation in structured argv is additional to the underlying action;
    unrestricted shell/script can conceal privilege use and is not parsed.
    """
    operation = binding.id
    params = parameters or {}
    if operation in _NO_APPROVAL or binding.read_only:
        return ()
    if operation == "proxmox.proxmox_guest_power":
        action = {"start": "guest.start", "stop": "guest.stop",
                  "shutdown": "guest.stop", "reboot": "guest.change",
                  "reset": "guest.change"}.get(params.get("action"), "guest.change")
    elif operation == "compose.compose_change_service_running":
        action = {"start": "container.start", "stop": "container.stop"}.get(
            params.get("action"), "container.change")
    else:
        action = _KNOWN.get(operation,
                            "external.mcp" if binding.module in {"external-mcp", "mcp-external"}
                            else "external.api")
    argv = params.get("argv")
    sudo = (isinstance(argv, (list, tuple)) and bool(argv)
            and isinstance(argv[0], str) and PurePosixPath(argv[0]).name == "sudo")
    return (action, "sudo.execute") if sudo else (action,)
