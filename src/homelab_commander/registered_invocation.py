"""Registered invocation stages called by the existing MCP server dispatcher.

The dispatcher retains admission, durable authorization and completion audit,
legacy grant consumption and error translation. These helpers isolate existing
stage responsibilities; they are not alternate entry points or policy engines.
"""
from __future__ import annotations

import json
import os
import secrets

from .approvals import ApprovalError
from .audit import safe_identity


def resolve_semantic_invocation(server, name, binding, parameters, *,
                                consumed_approval, operator_deliberate):
    """Return policy request, observed file effect, or existing refusal."""
    policy_request = None
    file_effect = None
    if server.invocation_policy is not None:
        from .policy_runtime import Outcome, PolicyStateError

        try:
            if binding is None or parameters is None:
                raise PolicyStateError("canonical operation unavailable")
            policy_request = server.invocation_policy.request(binding, parameters)
            if binding.id == "host-agent.file_write":
                from dataclasses import replace
                from .host_client import discover_file_effect, HostClientError, _file_expected_target
                token = _file_expected_target.set(policy_request.target)
                try:
                    file_effect = discover_file_effect(parameters["target"], parameters["path"])
                except HostClientError as exc:
                    raise PolicyStateError(str(exc)) from exc
                finally:
                    _file_expected_target.reset(token)
                policy_request = replace(policy_request, actions=("file." + file_effect,))
            if (consumed_approval is not None
                    and not consumed_approval.covers(
                        policy_request, int(server.invocation_policy.adapter.store.clock()))):
                server._audit("tools/call", name, "approval-denied")
                return None, None, {"isError": True, "content": [{"type": "text",
                        "text": "approved operation no longer matches"}]}
            decision = server.invocation_policy.adapter.decide(policy_request,
                consumed_approval=consumed_approval, operator_deliberate=operator_deliberate)
        except (PolicyStateError, ValueError, OSError):
            server._audit("tools/call", name, "approval-unavailable")
            return None, None, {"isError": True, "content": [{"type": "text", "text": "action policy unavailable"}]}
        if decision is not Outcome.ALLOW:
            asking = decision is Outcome.ASK
            server._audit("tools/call", name, "approval-denied" if asking else "denied")
            if asking and server.semantic_approval_queue is not None and consumed_approval is None:
                from .semantic_approvals import ContinuationError

                try:
                    job_id = server.semantic_approval_queue.park(policy_request, parameters)
                except (ContinuationError, ApprovalError, ValueError, OSError):
                    return None, None, {"isError": True, "content": [{"type": "text", "text": "approval unavailable"}]}
                return None, None, {"isError": True, "content": [{"type": "text",
                        "text": json.dumps({"status": "approval required", "job_id": job_id})}]}
            return None, None, {"isError": True, "content": [{"type": "text",
                    "text": "approval required" if asking else "operation forbidden"}]}
    return policy_request, file_effect, None


def lookup_legacy_grant(server, name, tool, args):
    """Return the existing grant, correlation reference, or refusal."""
    # Existing grant checks remain independent and unchanged.
    grant = None
    ref: dict[str, str] | None = None  # per-call correlation for approval-gated calls
    if tool.approval_class is not None:
        ref = {"call": secrets.token_hex(8)}
        # Identity is the server-side one; absent or unknown store/grant -> same refusal.
        try:
            if server.approvals is not None:
                grant = server.approvals.find(server.identity, name, tool.approval_class, args)
                if grant is not None:
                    ref = {"call": ref["call"], "grant": grant.id}  # type: ignore[index]
        except ApprovalError:
            server._audit("tools/call", name, "approval-unavailable", ref)
            return None, ref, {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
        if grant is None:
            server._audit("tools/call", name, "approval-denied", ref)
            return None, ref, {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
    return grant, ref, None


def execute_registered_handler(server, name, tool, args, *, binding, parameters,
                               policy_request, file_effect, consumed_approval,
                               operator_deliberate):
    """Apply the existing provider-specific execution contexts and call once."""
    if name == "api_read" and args.get("provider") == "diagnosis":
        from .diagnosis_targets import authorized_probes
        from .triage_results import actor_context

        def allowed_probe(legacy_name):
            probe = server.registry.get(legacy_name)
            return (probe is not None and probe.read_only and probe.approval_class is None
                    and server._available(legacy_name, probe))

        actor = safe_identity(server.identity)
        with authorized_probes(allowed_probe), actor_context(actor if actor == server.identity else None):
            text = tool.handler(args)
    else:
        if file_effect is not None:
            from .host_client import _file_write_effect, _file_expected_target
            token = _file_write_effect.set(file_effect)
            target_token = _file_expected_target.set(policy_request.target)
            try:
                text = tool.handler(args)
            finally:
                _file_write_effect.reset(token)
                _file_expected_target.reset(target_token)
        elif (server.invocation_policy is not None and binding is not None
              and binding.id in {"compose.compose_apply_stack", "compose.compose_update_service", "compose.compose_change_service_running", "compose.compose_restart_service", "compose.compose_remove_stack"}
              and policy_request.target and policy_request.target.startswith("remote-compose:")):
            from .policy_runtime import Outcome, PolicyStateError
            from .host_client import _file_expected_target, _host_exec_pinned_agent
            current_request = server.invocation_policy.request(binding, parameters)
            if (current_request != policy_request
                    or server.invocation_policy.adapter.decide(
                        current_request, consumed_approval=consumed_approval,
                        operator_deliberate=operator_deliberate) is not Outcome.ALLOW):
                raise PolicyStateError("Compose authorization changed")
            route = policy_request.target.split("|", 1)[0].removeprefix("remote-compose:")
            target_token = _file_expected_target.set(route)
            route_token = _host_exec_pinned_agent.set(route[6:] if route.startswith("agent:") else None)
            try:
                text = tool.handler(args)
            finally:
                _host_exec_pinned_agent.reset(route_token)
                _file_expected_target.reset(target_token)
        else:
            text = tool.handler(args)
    return text


def project_successful_result(name, args, tool, binding, parameters, text):
    """Project successful results only after the caller records completion."""
    if (binding is not None and parameters is not None and binding.id in {"compose.compose_update_service", "docker.check_container_update"}
            and os.environ.get("HOMELAB_COMMANDER_WEBHOOK_OUTPUT_CONFIG")):
        from .webhook_tune_compose import capture as capture_tune
        capture_tune(binding, parameters, text)
    # Optional History projection of numeric results already returned by
    # these two successful manual read operations. Never invokes a probe
    # or changes the existing audit/admission/result semantics.
    if name in {"docker_stats_container", "proxmox_guest_usage"} and os.environ.get("HOMELAB_COMMANDER_HISTORY_DB"):
        from .history_metrics import capture
        capture(name, args, tool.input_schema, text)
