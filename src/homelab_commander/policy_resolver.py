"""Resolve trusted policy context from registered provider metadata.

Configured target selectors here share the existing select_target semantics.
This is not a new provider allowlist; unhandled dynamic routing needs the
provider's own resolver before policy activation.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Callable

from .policy_runtime import PolicyStateError, ResolvedOperation, Scope
from .targets import TargetConfigError, select_target


# Scope is resolved from trusted built-in operation metadata. Explicit
# internal writes must never become external-client platform mutation paths.
_PLATFORM_WRITES = frozenset({"self-update.submit", "host-agent.install_command", "ssh.prepare", "ssh.revoke"})
_PLATFORM_READS = frozenset({"diagnosis.result", "diagnosis.history", "infrascan.snapshot", "ssh.list"})
_PLATFORM_READ_MODULES = frozenset({"self-update", "release-check", "webhook-in", "monitoring"})


def scope_for_binding(binding) -> Scope:
    if binding.id in _PLATFORM_WRITES:
        return Scope.PLATFORM_WRITE
    if binding.read_only and (binding.module in _PLATFORM_READ_MODULES or binding.id in _PLATFORM_READS):
        return Scope.PLATFORM_READ
    return Scope.CONNECTED_SYSTEM


def configured_resolver(*, dynamic: Mapping[str, Callable] | None = None):
    """Return a resolver of canonical provider target references.

    Binding is server-created, never a request-supplied schema. For adapters
    using targets.target_tool / target_operations, the target enum contains
    the exact configured labels. Resolve explicit and single-target implicit
    selection with the same helper as the provider. Dynamic routing (agent
    links, enrollment, SSH preparation, etc.) is supplied separately by the
    corresponding trusted provider; never equate a client string with a
    resolved identity.
    """
    dynamic = dict(dynamic or {})

    def resolve(binding, parameters):
        scope = scope_for_binding(binding)
        if scope is not Scope.CONNECTED_SYSTEM:
            return ResolvedOperation(scope, None)
        properties = binding.parameters.get("properties", {})
        selector = properties.get("target", {})
        labels = selector.get("enum")
        if (binding.module in {"proxmox", "docker", "compose", "gitea", "fritz", "external-mcp", "rest", "diagnosis"}
                and isinstance(labels, (tuple, list)) and labels
                and all(isinstance(x, str) for x in labels)):
            try:
                selected = select_target({label: label for label in labels}, parameters)
            except TargetConfigError as exc:
                raise PolicyStateError("configured provider target unavailable") from exc
            return ResolvedOperation(scope, f"{binding.module}:{selected}")
        if binding.id in dynamic:
            target = dynamic[binding.id](parameters)
            if not isinstance(target, str) or not target:
                raise PolicyStateError("dynamic target unresolved")
            return ResolvedOperation(scope, target)
        if "target" in properties or "agent_id" in properties:
            raise PolicyStateError("dynamic provider target resolver not connected")
        # A registered singleton provider/operation without a target selector
        # has no selectable host identity. Bind to the provider, not a string
        # in unrelated request arguments.
        return ResolvedOperation(scope, f"{binding.module}:configured")
    return resolve


def host_alias_resolver(environ):
    """Reuse current Host Agent route precedence without contacting a host.

    Agent-link aliases resolve to their enrolled id; managed/direct routes
    retain a configured logical alias, not credential or endpoint details.
    Dynamic enrollment aliases added elsewhere must extend the shared provider
    route lookup before this resolver can be enabled for them.
    """
    from .host_client import _outbound_catalog, HostClientError

    def resolve(parameters):
        target = parameters.get("target")
        if not isinstance(target, str):
            raise PolicyStateError("host target unresolved")
        try:
            rows, _ = _outbound_catalog(environ, tolerate_unavailable=True)
        except HostClientError as exc:
            raise PolicyStateError("host target unavailable") from exc
        row = rows.get(target)
        if row is not None:
            return f"agent:{row['agent_id']}" if row["transport"] == "outbound-agent" else f"host:{target}"
        raise PolicyStateError("host target unresolved")
    return resolve


def enrolled_agent_resolver(environ):
    from .host_client import _agent_roster, HostClientError

    def resolve(parameters):
        identity = parameters.get("agent_id")
        try:
            if isinstance(identity, str) and identity in _agent_roster(environ):
                return f"agent:{identity}"
        except HostClientError as exc:
            raise PolicyStateError("enrolled agent unavailable") from exc
        raise PolicyStateError("enrolled agent unresolved")
    return resolve
