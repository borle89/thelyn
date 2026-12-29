"""Shared MCP entry points for configured API providers."""
import json
import os

from dataclasses import dataclass
from typing import Any, Callable, NamedTuple


_LEGACY_MODULES = frozenset({"commander", "compose", "docker", "proxmox"})
_JOBS = {
    "gitea": frozenset({"ci_cancel", "ci_jobs", "ci_rerun_failed", "ci_runs", "workflow_dispatch"}),
    "proxmox": frozenset({"proxmox_clone_guest", "proxmox_create_snapshot", "proxmox_guest_backup",
        "proxmox_guest_power", "proxmox_guest_migrate", "proxmox_guest_delete", "proxmox_guest_restore", "proxmox_qemu_pause",
        "proxmox_restore_status", "proxmox_rollback_snapshot", "proxmox_task_status", "proxmox_verify_clone"}),
    "self-update": frozenset({"status", "submit"}),
    "host-agent": frozenset({"update_status", "package_job", "package_job_status"}),
}
_TRANSFERS = {
    "host-agent": frozenset({"file_read", "file_write"}),
    "docker": frozenset({"docker_pull_image"}),
    "gitea": frozenset({"git_fetch", "git_push", "repository_file", "repository_file_update", "pull_request_file_update", "pull_request_file_create"}),
}
_CONFIGURATION = {
    "compose": frozenset({"compose_apply_stack", "compose_plan_service_config"}),
    "docker": frozenset({"docker_get_container_resources", "docker_update_container_resources"}),
    "proxmox": frozenset({"proxmox_guest_config", "proxmox_guest_pending", "proxmox_guest_rename",
        "proxmox_guest_resources", "proxmox_guest_startup"}),
    "ssh": frozenset({"prepare", "revoke"}),
}


def legacy_module(name: str) -> str | None:
    prefix, _, _ = name.partition("_")
    if prefix == "commander":
        return "core"
    return prefix if prefix in _LEGACY_MODULES else None


def binding_category(module: str, resource: str, *, read_only: bool) -> str:
    for category, grouping in (("operation_job", _JOBS), ("operation_transfer", _TRANSFERS),
                               ("operation_configure", _CONFIGURATION)):
        if resource in grouping.get(module, ()):
            return category
    return "operation_query" if read_only else "operation_execute"


DESCRIPTIONS = {
    "operation_discover": "Discover registered operations, targets and schemas. Prefer a matching structured operation over generic command or shell execution.",
    "operation_query": "Run a registered read or diagnostic operation.",
    "operation_execute": "Run a registered action. Prefer a matching structured operation; command and shell execution has separate policy and the target identity’s privileges.",
    "operation_job": "Run a registered job operation.",
    "operation_transfer": "Run a registered data or file transfer operation.",
    "operation_configure": "Run a registered configuration operation.",
}
_DISCOVER = "operation_discover"
_READ_ONLY = frozenset({_DISCOVER, "operation_query"})
_OLD_GENERIC = frozenset({"api_catalog", "api_read", "api_write"})


def public_tools():
    """Schemas apply to the envelope; discovery describes each action schema."""
    return [
        {"name": name, "description": description,
         "inputSchema": {
             "type": "object",
             "properties": ({"operation": {"type": "string"}, "module": {"type": "string"}}
                            if name == _DISCOVER else
                            {"operation": {"type": "string"}, "parameters": {"type": "object"}}),
             "required": [] if name == _DISCOVER else ["operation", "parameters"],
             "additionalProperties": False,
         },
         "annotations": {"readOnlyHint": name in _READ_ONLY}}
        for name, description in DESCRIPTIONS.items()
    ]


@dataclass(frozen=True)
class Binding:
    module: str
    resource: str
    legacy_name: str
    tool: str
    description: str
    parameters: dict[str, Any]
    generic: bool = False
    read_only: bool = False

    @property
    def id(self):
        return f"{self.module}.{self.resource}"

    def canonical(self, parameters):
        if self.generic:
            return {"provider": self.module, "resource": self.resource, "parameters": parameters}
        return parameters

    def describe(self):
        # The existing browser endpoint retains its Compose diagnosis route.
        # Completed projected results are read-only; the other diagnostic probes
        # are not exposed as fresh browser execution routes.
        web_read = (self.read_only and self.generic and
                    (self.module != "diagnosis" or self.resource in {"compose_service", "result", "history"})
                    and self.module not in {"fritz", "release-check"}
                    and (self.module, self.resource) != ("host-agent", "update_status"))
        result = {"id": self.id, "module": self.module, "tool": self.tool,
                  "description": self.description, "parameters": self.parameters,
                  "read_only": self.read_only, "web_read": web_read}
        if self.id in {"host-agent.host_exec", "host-agent.guest_exec", "docker.docker_exec_container"}:
            result["description"] += (" Prefer a matching structured operation. Generic execution is governed by "
                                      "shell.command and can use the target execution identity’s full privileges.")
        target = self.parameters.get("properties", {}).get("target", {}).get("enum")
        if isinstance(target, (list, tuple)):
            result["targets"] = list(target)
        return result


def bindings(registry):
    result = {}
    for name, legacy in registry.items():
        candidates = ()
        if name in {"api_read", "api_write"}:
            candidates = ((module, resource, description, schema, True)
                          for module, resource, description, schema in legacy.operation_descriptors)
        elif name not in _OLD_GENERIC:
            module = legacy_module(name)
            if module is not None:
                candidates = ((module, name, legacy.description, legacy.input_schema, False),)
        for module, resource, description, schema, generic in candidates:
            public = binding_category(module, resource, read_only=legacy.read_only)
            if public not in DESCRIPTIONS or public == _DISCOVER:
                continue
            entry = Binding(module, resource, name, public, description, schema, generic, read_only=legacy.read_only)
            key = public, entry.id
            if key in result:
                raise ValueError("ambiguous public operation binding")
            result[key] = entry
    return result


def discover(registry_bindings, filters, available):
    operations = []
    host_targets = None
    target_status = None
    for _, entry in sorted(registry_bindings.items()):
        if (not available(entry.legacy_name)
                or ("operation" in filters and entry.id != filters["operation"])
                or ("module" in filters and entry.module != filters["module"])):
            continue
        description = entry.describe()
        host_operation = ((entry.module == "host-agent" and "target" in
                           entry.parameters.get("properties", {}))
                          or (entry.module == "diagnosis" and entry.resource in ("linux_host", "linux_service", "linux_guest"))
                          or (entry.module == "ssh" and entry.resource in {"test", "revoke"}))
        enrolled_identity_operation = (entry.module == "host-agent" and
                                       entry.resource in ("update", "update_status"))
        if host_operation or enrolled_identity_operation:
            from .host_client import _outbound_catalog, HostClientError
            if host_targets is None:
                try:
                    host_targets, target_status = _outbound_catalog(tolerate_unavailable=True)
                except HostClientError:
                    host_targets, target_status = {}, "unavailable"
            if enrolled_identity_operation:
                # The update job API deliberately takes the enrolled ID, not
                # an alias. Supply the actual mapping without a new tool or
                # an incompatible parameter rename.
                identities = {}
                for row in host_targets.values():
                    if row["transport"] != "outbound-agent":
                        continue
                    identity = row["agent_id"]
                    item = identities.setdefault(identity, {"agent_id": identity,
                        "aliases": [], "connection": row.get("connection", "unknown")})
                    item["aliases"].append(row["target"])
                for item in identities.values():
                    item["aliases"].sort()
                description["agent_details"] = [identities[k] for k in sorted(identities)]
                description["agent_ids"] = sorted(identities)
                description["target_discovery"] = target_status
                operations.append(description)
                continue
            targets = host_targets.values()
            outbound_only = entry.resource in (
                "observation_start", "observation_events")
            general_exec = entry.module == "host-agent" and entry.resource in ("host_exec", "package_check", "package_candidates", "package_job", "package_job_status", "file_read", "file_write")
            managed_only = (entry.resource in ("host_logs", "guest_exec", "guest_logs", "linux_guest")
                            or (entry.module == "ssh" and entry.resource in {"test", "revoke"}))
            if outbound_only:
                targets = [row for row in targets if row["transport"] == "outbound-agent"]
            elif managed_only:
                targets = [row for row in targets if row["transport"] == "managed-ssh"]
            elif general_exec:
                targets = [row for row in targets if row["transport"] in {"managed-ssh", "outbound-agent"}]
            rows = sorted(targets, key=lambda row: row["target"])
            # Preserve the old catalog when constructed with an injected
            # environment. Actual runtime discovery includes paired targets.
            if rows or target_status == "unavailable" or os.environ.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
                description["target_details"] = rows
                description["target_discovery"] = target_status
                names = {row["target"] for row in rows}
                if not (outbound_only or managed_only or general_exec):
                    names |= set(description.get("targets", []))
                description["targets"] = sorted(names)
        operations.append(description)
    return {"operations": operations}



class _APIResource(NamedTuple):
    """Named view of the existing provider tuple, internal to API dispatch."""

    description: str
    handler: Callable[..., Any]
    required: dict[str, Any]
    optional: dict[str, Any]
    validate: Callable[[dict[str, Any]], bool]

    def schema(self):
        return {"type": "object", "properties": {**self.required, **self.optional},
                "required": list(self.required), "additionalProperties": False}


def api_tools(tool_type, providers):
    by_provider = {
        provider: {
            mode: {name: _APIResource(description, fn, required, optional, validate)
                   for name, description, fn, required, optional, validate in operations}
            for mode, operations in modes.items() if operations
        }
        for provider, modes in providers.items()
    }

    def catalog(arguments):
        provider = arguments.get("provider")
        chosen = by_provider.items() if not provider else [(provider, by_provider[provider])]
        return json.dumps({"providers": {
            name: {
                mode: {
                    resource: {"description": descriptor.description,
                               "parameters": descriptor.schema()}
                    for resource, descriptor in registered.items()
                }
                for mode, registered in modes.items()
            } for name, modes in chosen
        }}, ensure_ascii=True)

    def valid_catalog(arguments):
        return not arguments or (set(arguments) == {"provider"}
                                 and isinstance(arguments["provider"], str)
                                 and arguments["provider"] in by_provider)

    def operation_tool(mode):
        def route(arguments):
            if set(arguments) != {"provider", "resource", "parameters"}:
                return None
            name, resource = arguments["provider"], arguments["resource"]
            if not isinstance(name, str) or not isinstance(resource, str):
                return None
            return by_provider.get(name, {}).get(mode, {}).get(resource)

        def valid(arguments):
            match = route(arguments)
            return bool(match and isinstance(arguments["parameters"], dict)
                        and match.validate(arguments["parameters"]))

        def invoke(arguments):
            match = route(arguments)
            return json.dumps(match.handler(**arguments["parameters"]), ensure_ascii=True)

        supported = {"type": "string", "enum": sorted(name for name, modes in by_provider.items() if mode in modes)}
        return tool_type(name=f"api_{mode}",
                         description=f"{mode.title()} a resource using a configured API. Use api_catalog for its parameters.",
                         input_schema={"type": "object", "properties": {
                             "provider": supported, "resource": {"type": "string"}, "parameters": {"type": "object"}},
                             "required": ["provider", "resource", "parameters"], "additionalProperties": False},
                         handler=invoke, validate_arguments=valid, read_only=mode == "read",
                         operation_descriptors=tuple(
                             (provider, resource, descriptor.description, descriptor.schema())
                             for provider, modes in by_provider.items()
                             for resource, descriptor in modes.get(mode, {}).items()
                         ))

    provider = {"type": "string", "enum": sorted(by_provider)}
    return (tool_type(name="api_catalog", description="List configured API providers and their resource schemas.",
                      input_schema={"type": "object", "properties": {"provider": provider},
                                    "additionalProperties": False},
                      handler=catalog, validate_arguments=valid_catalog),
            *(operation_tool(mode) for mode in ("read", "write")
              if any(mode in modes for modes in by_provider.values())))


def legacy_proxmox_configured(env):
    from pathlib import Path

    path = env.get("HOMELAB_COMMANDER_PROXMOX_CONFIG")
    return bool(path and Path(path).is_file())


def infrastructure_configured(env):
    """Check selected modules without contacting the configured services."""
    from .docker import DOCKER_TARGETS_ENV, read_docker_targets
    from .proxmox import configured_proxmox_targets

    docker = (bool(read_docker_targets(env)) if env.get(DOCKER_TARGETS_ENV)
              else bool(env.get("HOMELAB_COMMANDER_DOCKER_SOCKET")))
    proxmox = (bool(configured_proxmox_targets(env)) if env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG")
               else legacy_proxmox_configured(env))
    from .infrascan import profile_sources_configured
    return bool(docker or proxmox or profile_sources_configured(env))


def docker_host_api_operations(env):
    """List configured Docker targets and probe one Engine without changing it."""
    from .docker import DOCKER_TARGETS_ENV, Docker, DockerError, read_docker_targets
    from .targets import target_operations
    from . import tune_docker
    from .docker import FULL_ID

    if env.get(DOCKER_TARGETS_ENV):
        targets = read_docker_targets(env)
    elif env.get("HOMELAB_COMMANDER_DOCKER_SOCKET"):
        targets = {"local": {"socket": env["HOMELAB_COMMANDER_DOCKER_SOCKET"]}}
    else:
        return None
    targets = {name: cfg for name, cfg in targets.items() if "host" not in cfg}
    if not targets:
        return None

    def hosts():
        return {"hosts": [{"target": name, "transport": "https" if "url" in cfg else "unix"}
                          for name, cfg in sorted(targets.items())]}

    def status():
        data = Docker()._request("GET", "/version", (200,))
        if not isinstance(data, dict) or not isinstance(data.get("ApiVersion"), str) or not data["ApiVersion"]:
            raise DockerError("Invalid Docker Engine version response")
        return {"reachable": True, **{
            key: data[key] for key in ("Version", "ApiVersion", "Os", "Arch")
            if isinstance(data.get(key), str)
        }}

    def no_arguments(args):
        return not args

    def container_id(args):
        return (set(args) == {"container_id"} and isinstance(args["container_id"], str)
                and FULL_ID.fullmatch(args["container_id"]) is not None)

    probe = target_operations({"read": (
        ("host_status", "Verify read access to one configured Docker Engine.", status, {}, {}, no_arguments),
        ("update_inventory", "List deployed Docker containers with their Compose identities without registry requests.",
         lambda: tune_docker.inventory(Docker()), {}, {}, no_arguments),
        ("check_container_update", "Compare one full container ID against current registry digest without pulling or applying images.",
         lambda container_id: tune_docker.check_container(Docker(), container_id),
         {"container_id": {"type": "string"}}, {}, container_id),
    )}, "docker", targets)
    return {"read": (
        ("hosts", "List configured Docker host names without contacting them.", hosts, {}, {}, no_arguments),
        *probe["read"],
    )}


def managed_ssh_api_operations(env):
    """Expose the existing managed SSH onboarding operations through the generic API."""
    from pathlib import Path
    from subprocess import SubprocessError

    from . import host_client, managed_ssh_state

    state = env.get(host_client._MANAGED_ENV)
    if not state:
        return None
    root = Path(state)

    def valid_test(args):
        return (set(args) == {"target"} and isinstance(args["target"], str)
                and host_client._MANAGED_ALIAS.fullmatch(args["target"]) is not None)

    def valid_prepare(args):
        if not {"target", "host", "user", "fingerprint"} <= args.keys() <= {
            "target", "host", "user", "fingerprint", "port", "name",
        }:
            return False
        if ("name" in args and not managed_ssh_state.valid_name(args["name"])):
            return False
        if not valid_test({"target": args["target"]}) or not isinstance(args["fingerprint"], str):
            return False
        try:
            host_client._check_destination(args["host"], args["user"], args.get("port", 22))
        except host_client.HostClientError:
            return False
        return host_client._FINGERPRINT.fullmatch(args["fingerprint"]) is not None

    def prepare(target, host, user, fingerprint, port=22, name=None):
        try:
            command = host_client._prepare_managed(root, target, host, user, port, fingerprint, **({"name": name} if name is not None else {}))
        except (OSError, SubprocessError, ValueError):
            raise host_client.HostClientError("SSH configuration unavailable") from None
        return {"target": target, "install_command": command}

    def test(target):
        return managed_ssh_state.test(env, target)

    def profiles():
        return managed_ssh_state.list_profiles(env)

    def revoke(target):
        return managed_ssh_state.revoke(env, target)

    return {
        "read": (
            ("test", "Verify SSH login with one managed target's pinned host key and identity.",
             test, {"target": {"type": "string"}}, {}, valid_test),
            ("list", "List configured SSH profiles and their last recorded tests without contacting hosts.",
             profiles, {}, {}, lambda args: not args),
        ),
        "write": (
            ("prepare", "Verify an SSH host fingerprint, create a managed identity, and return a public-key install command.",
             prepare, {field: {"type": "string"} for field in ("target", "host", "user", "fingerprint")},
             {"port": {"type": "integer", "minimum": 1, "maximum": 65535, "default": 22},
              "name": {"type": "string", "minLength": 1, "maxLength": 120}}, valid_prepare),
            ("revoke", "Disable one managed SSH profile, remove its public key, verify SSH rejects the same key, then delete the private key. Retry pending revocations.",
             revoke, {"target": {"type": "string"}}, {}, valid_test),
        ),
    }


def configured_api_providers(env, *, infrastructure=None):
    """Assemble the same configured provider catalog for stdio and Web UI."""
    from .external_mcp import MODULE as EXTERNAL_MCP_MODULE, configured_external_mcp
    from .gitea import configured_gitea_targets
    from .rest_provider import RestError, configured_rest_providers
    from .targets import target_operations

    from .package_cli import self_update_operations
    from .release_check import operations as release_check_operations

    providers = configured_rest_providers(env)
    releases = release_check_operations(env)
    if releases:
        providers["release-check"] = releases
    if env.get("HOMELAB_COMMANDER_FRITZ_TARGETS_CONFIG"):
        from .fritz_provider import fritz_operations

        fritz = fritz_operations(env)
        if fritz:
            if "fritz" in providers:
                raise RestError("Conflicting FRITZ! module name")
            providers["fritz"] = fritz
    external = configured_external_mcp(env)
    if external:
        if EXTERNAL_MCP_MODULE in providers:
            raise RestError("Conflicting external MCP module name")
        providers[EXTERNAL_MCP_MODULE] = external
    updater = self_update_operations(env)
    if updater:
        providers["self-update"] = updater
    docker_hosts = docker_host_api_operations(env)
    if docker_hosts:
        providers["docker"] = docker_hosts
    gitea = configured_gitea_targets(env)
    if gitea:
        from .gitea_tools import gitea_api_operations

        tools = gitea_api_operations()
        providers["gitea"] = (target_operations(tools, "gitea", gitea)
                               if env.get("HOMELAB_COMMANDER_GITEA_TARGETS_CONFIG") else tools)
    if env.get("HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG"):
        from .webhook_out import _destinations, webhook_api_operations

        if _destinations(env):
            providers["webhook-out"] = webhook_api_operations()
        from .platform_webhooks import event_api_operations
        event_operations = event_api_operations(env)
        if event_operations:
            outgoing = providers.setdefault("webhook-out", {})
            for mode, operations in event_operations.items():
                outgoing[mode] = (*outgoing.get(mode, ()), *operations)
    if env.get("HOMELAB_COMMANDER_WEBHOOKS_CONFIG"):
        from .webhook_tools import webhook_api_operations as incoming_webhook_operations
        from .webhooks import load_settings

        if load_settings(env, allow_empty=True).routes:
            providers["webhook-in"] = incoming_webhook_operations()
            from .monitoring_events import monitoring_operations
            providers["monitoring"] = monitoring_operations()
    if infrastructure is None:
        infrastructure = infrastructure_configured(env)
    if infrastructure:
        from .infrascan_tools import infrascan_api_operations

        providers["infrascan"] = infrascan_api_operations()
    ssh = managed_ssh_api_operations(env)
    if ssh:
        providers["ssh"] = ssh
    if (env.get("HOMELAB_COMMANDER_HOSTS_CONFIG") or ssh or env.get("HOMELAB_COMMANDER_AGENT_LINKS")
            or env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET")):
        from pathlib import Path

        from .host_client import _configured_agent_links, _managed_profiles, configured_hosts, host_agent_api_operations

        state = Path(env["HOMELAB_COMMANDER_SSH_STATE"]) if ssh else None
        has_state = state is not None and (state.exists() or state.is_symlink())
        if (configured_hosts(env) or (has_state and _managed_profiles(env)) or _configured_agent_links(env)
                or env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET")):
            providers["host-agent"] = host_agent_api_operations(env)
    from .agent_enrollment import agent_install_api_operation, issuer_from_env

    issue_agent_install = issuer_from_env(env)
    if issue_agent_install is not None:
        agent_provider = providers.setdefault("host-agent", {})
        agent_provider["write"] = (*agent_provider.get("write", ()),
                                   agent_install_api_operation(issue_agent_install))
    from .agent_update import update_actions, update_api_operations

    actions = update_actions(env)
    if actions is not None:
        agent_provider = providers.setdefault("host-agent", {})
        for mode, operations in update_api_operations(actions).items():
            agent_provider[mode] = (*agent_provider.get(mode, ()), *operations)

    from .diagnosis import diagnosis_api_operations

    providers["diagnosis"] = diagnosis_api_operations(
        env, self_update=updater, inbound="webhook-in" in providers,
    )
    from .extensions import add_read_operations

    add_read_operations(env, providers)
    return providers
