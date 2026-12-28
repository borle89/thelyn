"""Minimal MCP server over stdio (newline-delimited JSON-RPC 2.0).

The local entry point needs no policy or approval setup. It offers only the
early Thelyn tools listed below. Deployments that already configure an
identity, policy or approval socket retain their original admission rules. An audit sink must be configured
explicitly in legacy mode; the local entry point defaults to stderr. Approvals for consent-requiring tools come
only from the separate approval service (HOMELAB_COMMANDER_APPROVAL_SOCKET); this process never
opens grants, ledger or anchor, see docs/WEB-OPERATIONS.md.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
from typing import IO, Any

from . import __version__, error_catalog
from .approval_service import RemoteApprovals, store_from_env
from .approvals import KNOWN_CLASSES, ApprovalError, ApprovalStore
from .audit import AuditConfigError, AuditError, Sink, StreamSink, safe_identity, sink_from_env
from .policy import EMPTY_POLICY, Policy, PolicyError, load_policy
from .proxmox_admin import ProxmoxAdminError
from .docker import DockerError
from .gitea import GiteaError
from .tools import REGISTRY, Tool
from .api_tools import bindings, discover, public_tools

PROTOCOL_VERSION = "2025-06-18"
MAX_LINE_BYTES = 1024 * 1024
_CHUNK = 64 * 1024
LOCAL_TOOLS = frozenset({"commander_info", "commander_error_lookup", "commander_owned_files", "proxmox_list_guests", "proxmox_guest_status", "proxmox_guest_usage", "proxmox_guest_power", "proxmox_task_status",
                         "proxmox_list_snapshots", "proxmox_create_snapshot", "proxmox_rollback_snapshot",
                         "proxmox_list_nodes", "proxmox_list_node_storage", "proxmox_storage_content", "proxmox_list_node_networks",
                         "proxmox_guest_backup", "proxmox_guest_restore", "proxmox_guest_startup", "proxmox_restore_status", "proxmox_guest_config", "proxmox_guest_id", "proxmox_guest_pending", "proxmox_guest_rename", "proxmox_guest_resources",
                         "proxmox_clone_guest", "proxmox_qemu_pause", "proxmox_verify_clone"})
LOCAL_WRITE_TOOLS = frozenset({"proxmox_guest_backup", "proxmox_guest_restore", "proxmox_guest_startup", "proxmox_guest_power", "proxmox_create_snapshot", "proxmox_rollback_snapshot",
                               "proxmox_guest_rename", "proxmox_guest_resources", "proxmox_clone_guest", "proxmox_qemu_pause"})
LEGACY_OPTIONS = ("HOMELAB_COMMANDER_IDENTITY", "HOMELAB_COMMANDER_POLICY",
                  "HOMELAB_COMMANDER_APPROVAL_SOCKET")

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_NOT_INITIALIZED = -32002

# Audit placeholders: client-controlled names are never written to the audit log.
AUDIT_UNREGISTERED = "<unregistered>"
AUDIT_INVALID = "<invalid>"
AUDIT_NONE = "-"


def _valid_id(rid: Any) -> bool:
    # MCP: request ids are strings or integers, never null (bool is an int subclass).
    return isinstance(rid, str) or (isinstance(rid, int) and not isinstance(rid, bool))


class Server:
    def __init__(
        self,
        policy: Policy | None = EMPTY_POLICY,
        identity: str | None = None,
        registry: dict[str, Tool] | None = None,
        audit: Sink | IO[str] | None = None,
        approvals: ApprovalStore | RemoteApprovals | None = None,
        local_tools: frozenset[str] = LOCAL_TOOLS,
        local_writes: frozenset[str] = LOCAL_WRITE_TOOLS,
        invocation_policy=None,
        semantic_approval_queue=None,
    ) -> None:
        self.policy = policy
        self.local_tools = local_tools
        self.local_writes = local_writes
        # Optional trusted runtime wiring; existing entry points do not infer a role.
        self.invocation_policy = invocation_policy
        self.semantic_approval_queue = semantic_approval_queue
        self.identity = identity
        self.registry = REGISTRY if registry is None else registry
        for t in self.registry.values():  # a consent-requiring tool must be well-formed, else no start
            if t.approval_class is not None and (t.approval_class not in KNOWN_CLASSES or t.read_only):
                raise ValueError("invalid approval class")
        self.operation_bindings = bindings(self.registry)
        self.approvals = approvals
        self.audit: Sink | None = StreamSink(audit) if audit is not None and not hasattr(audit, "emit") else audit  # type: ignore[arg-type,assignment]
        self.audit_failures = 0  # events that could not be recorded (best-effort paths)
        # Lifecycle: new -> initializing (initialize answered) -> ready (notifications/initialized).
        self._state = "new"

    def _emit(self, event: str, tool: str, outcome: str, extra: dict[str, str] | None = None) -> None:
        """Write one record or raise AuditError. Fixed vocabulary only: a registered
        tool name or a placeholder, plus an outcome; never client-supplied names,
        arguments or results (may be sensitive or unbounded)."""
        if self.audit is None:  # no sink is an audit failure, never a silent skip
            raise AuditError("no audit sink")
        if tool not in (AUDIT_NONE, AUDIT_INVALID) and tool not in self.registry:
            tool = AUDIT_UNREGISTERED
        record = {"event": event, "identity": safe_identity(self.identity), "tool": tool, "outcome": outcome}
        if extra:  # server-generated/validated identifiers and static catalogue codes, never client content
            record.update(extra)
        try:
            self.audit.emit(record)
        except AuditError:
            from .webhook_platform_incidents import capture_audit
            capture_audit(False)
            raise
        else:
            from .webhook_platform_incidents import capture_audit
            capture_audit(True)

    def _audit(self, event: str, tool: str, outcome: str, extra: dict[str, str] | None = None) -> bool:
        """Best effort, for events that precede no action (denials, protocol errors).
        A sink failure never turns a denial into an allow; it is counted and reported
        on stderr with a constant message."""
        try:
            self._emit(event, tool, outcome, extra)
            return True
        except AuditError:
            self._note_failure()
            return False

    def _note_failure(self) -> None:
        # Constant message, once per process; the counter keeps the full tally.
        if self.audit_failures == 0:
            print("homelab-commander: audit write failed", file=sys.stderr, flush=True)
        self.audit_failures += 1

    def record_lifecycle(self, outcome: str) -> None:
        """Strict: raises AuditError (used for the start record; startup is refused on failure)."""
        self._emit("server", AUDIT_NONE, outcome)

    def _available(self, name: str, tool: Tool) -> bool:
        if self.policy is None:
            return (name == tool.name and name in self.local_tools and (tool.read_only or name in self.local_writes)
                    and tool.approval_class is None)
        if name in LOCAL_WRITE_TOOLS:
            return False  # local addition must not widen a configured legacy deployment
        return self.policy.allows(self.identity, name)

    def _visible(self) -> list[Tool]:
        return [t for n, t in sorted(self.registry.items()) if self._available(n, t)]

    @staticmethod
    def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    def handle(self, msg: Any) -> dict[str, Any] | None:
        from .secret_mask import begin, end, mask_payload
        scope = begin()
        try:
            response = self._handle(msg)
            if response is not None and isinstance(msg, dict) and msg.get("method") == "tools/call":
                if "result" in response:
                    response["result"] = mask_payload(response["result"])
                if "error" in response:
                    response["error"] = mask_payload(response["error"])
            return response
        finally:
            end(scope)

    def _handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return self._error(None, ERR_INVALID_REQUEST, "invalid request")
        is_notification = "id" not in msg
        rid = msg.get("id")
        if not is_notification and not _valid_id(rid):
            return self._error(None, ERR_INVALID_REQUEST, "invalid request")
        method = msg["method"]
        params = msg.get("params", {})
        if not isinstance(params, dict):  # JSON-RPC: params, if present, is an object here
            if method == "tools/call":
                self._audit("tools/call", AUDIT_INVALID, "invalid-params")
            return None if is_notification else self._error(rid, ERR_INVALID_PARAMS, "params must be an object")

        if is_notification:
            return self._notification(method)
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "initialize":
            return self._initialize(rid, params)
        if method in ("tools/list", "tools/call") and self._state != "ready":
            if method == "tools/call":
                self._audit(method, AUDIT_NONE, "not-initialized")
            return self._error(rid, ERR_NOT_INITIALIZED, "server not initialized")
        if method == "tools/list":
            result: dict[str, Any] = {"tools": public_tools()}
        elif method == "tools/call":
            result_or_none = self._call(params)
            if result_or_none is None:
                return self._error(rid, ERR_INVALID_PARAMS, "invalid tool call")
            result = result_or_none
        else:
            return self._error(rid, ERR_METHOD_NOT_FOUND, "method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _notification(self, method: str) -> None:
        # Notifications get no response and must never run a tool handler.
        if method == "notifications/initialized":
            if self._state == "initializing":
                self._state = "ready"
        elif method == "tools/call":
            self._audit(method, AUDIT_NONE, "rejected-notification")
        return None

    def _initialize(self, rid: Any, params: dict[str, Any]) -> dict[str, Any]:
        if self._state != "new":
            return self._error(rid, ERR_INVALID_REQUEST, "already initialized")
        info = params.get("clientInfo")
        if (
            not isinstance(params.get("protocolVersion"), str)
            or not isinstance(params.get("capabilities"), dict)
            or not isinstance(info, dict)
            or not isinstance(info.get("name"), str)
            or not isinstance(info.get("version"), str)
        ):
            return self._error(rid, ERR_INVALID_PARAMS, "invalid initialize params")
        self._state = "initializing"
        # Version negotiation: always answer with the one version we support; the
        # client decides whether to continue.
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "homelab-commander", "version": __version__},
            },
        }

    def _call(self, params: dict[str, Any]) -> dict[str, Any] | None:
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(args, dict):
            self._audit("tools/call", AUDIT_INVALID, "invalid-params")
            return None
        if name == "operation_discover":
            if set(args) - {"operation", "module"} or any(
                not isinstance(value, str) or not value for value in args.values()
            ):
                self._audit("tools/call", AUDIT_INVALID, "invalid-arguments", {"error_code": error_catalog.INVALID_REQUEST})
                return error_catalog.tool_error("unexpected arguments", error_catalog.INVALID_REQUEST)
            try:
                self._emit("operation/discover", AUDIT_NONE, "authorized")
                answer = discover(self.operation_bindings, args,
                                  lambda legacy: self._available(legacy, self.registry[legacy]))
                self._emit("operation/discover", AUDIT_NONE, "ok")
            except AuditError:
                self._note_failure()
                return error_catalog.tool_error("audit unavailable", error_catalog.SERVICE_UNAVAILABLE)
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(answer)}]}
        if name not in {"operation_query", "operation_execute", "operation_job",
                        "operation_transfer", "operation_configure"}:
            self._audit("tools/call", AUDIT_UNREGISTERED, "denied")
            return {"isError": True, "content": [{"type": "text", "text": "tool not available"}]}
        if (set(args) != {"operation", "parameters"} or not isinstance(args["operation"], str)
                or not isinstance(args["parameters"], dict)):
            self._audit("tools/call", AUDIT_INVALID, "invalid-arguments", {"error_code": error_catalog.INVALID_REQUEST})
            return error_catalog.tool_error("unexpected arguments", error_catalog.INVALID_REQUEST)
        binding = self.operation_bindings.get((name, args["operation"]))
        if binding is None:
            self._audit("tools/call", AUDIT_UNREGISTERED, "denied")
            return {"isError": True, "content": [{"type": "text", "text": "tool not available"}]}
        return self._call_registered(binding.legacy_name, binding.canonical(args["parameters"]),
                                     binding=binding, parameters=args["parameters"])

    def _call_registered(self, name: str, args: dict[str, Any], *, binding=None,
                         parameters=None, consumed_approval=None, operator_deliberate=False) -> dict[str, Any]:
        # Same response for unknown and unauthorized tools: no existence oracle.
        tool = self.registry.get(name)
        if tool is None or not self._available(name, tool):
            self._audit("tools/call", name, "denied")
            return {"isError": True, "content": [{"type": "text", "text": "tool not available"}]}
        if tool.approval_class is None and (
            (tool.validate_arguments is None and bool(args))
            or (tool.validate_arguments is not None and not tool.validate_arguments(args))
        ):  # argument-bearing tools must validate their complete typed input
            self._audit("tools/call", name, "invalid-arguments", {"error_code": error_catalog.INVALID_REQUEST})
            return error_catalog.tool_error("unexpected arguments", error_catalog.INVALID_REQUEST)
        file_effect = None
        if self.invocation_policy is not None:
            from .policy_runtime import Outcome, PolicyStateError

            try:
                if binding is None or parameters is None:
                    raise PolicyStateError("canonical operation unavailable")
                policy_request = self.invocation_policy.request(binding, parameters)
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
                            policy_request, int(self.invocation_policy.adapter.store.clock()))):
                    self._audit("tools/call", name, "approval-denied")
                    return {"isError": True, "content": [{"type": "text",
                            "text": "approved operation no longer matches"}]}
                decision = self.invocation_policy.adapter.decide(policy_request,
                    consumed_approval=consumed_approval, operator_deliberate=operator_deliberate)
            except (PolicyStateError, ValueError, OSError):
                self._audit("tools/call", name, "approval-unavailable")
                return {"isError": True, "content": [{"type": "text", "text": "action policy unavailable"}]}
            if decision is not Outcome.ALLOW:
                asking = decision is Outcome.ASK
                self._audit("tools/call", name, "approval-denied" if asking else "denied")
                if asking and self.semantic_approval_queue is not None and consumed_approval is None:
                    from .semantic_approvals import ContinuationError

                    try:
                        job_id = self.semantic_approval_queue.park(policy_request, parameters)
                    except (ContinuationError, ApprovalError, ValueError, OSError):
                        return {"isError": True, "content": [{"type": "text", "text": "approval unavailable"}]}
                    return {"isError": True, "content": [{"type": "text",
                            "text": json.dumps({"status": "approval required", "job_id": job_id})}]}
                return {"isError": True, "content": [{"type": "text",
                        "text": "approval required" if asking else "operation forbidden"}]}
        # Existing grant checks remain independent and unchanged.
        grant = None
        ref: dict[str, str] | None = None  # per-call correlation for approval-gated calls
        if tool.approval_class is not None:
            ref = {"call": secrets.token_hex(8)}
            # Identity is the server-side one; absent or unknown store/grant -> same refusal.
            try:
                if self.approvals is not None:
                    grant = self.approvals.find(self.identity, name, tool.approval_class, args)
                    if grant is not None:
                        ref = {"call": ref["call"], "grant": grant.id}  # type: ignore[index]
            except ApprovalError:
                self._audit("tools/call", name, "approval-unavailable", ref)
                return {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
            if grant is None:
                self._audit("tools/call", name, "approval-denied", ref)
                return {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
        # Audit before action: no durable "authorized" record, no handler run.
        try:
            self._emit("tools/call", name, "authorized", ref)
        except AuditError:
            self._note_failure()
            return error_catalog.tool_error("audit unavailable", error_catalog.SERVICE_UNAVAILABLE)
        if grant is not None:
            # Consume (fsynced, under flock) after the audit record and before the handler:
            # exactly one concurrent caller wins. A loser, an expired or a failed consume ends
            # as approval-denied/-unavailable with the grant id; no effect occurred.
            try:
                won = self.approvals.consume(grant)  # type: ignore[union-attr]
            except ApprovalError:
                self._audit("tools/call", name, "approval-unavailable", ref)
                return {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
            if not won:
                self._audit("tools/call", name, "approval-denied", ref)
                return {"isError": True, "content": [{"type": "text", "text": "approval required"}]}
            # The grant is now burned. The handler runs only if this record is durable too, so
            # "approval-consumed" in the audit marks the point from which the outcome is unknown.
            try:
                self._emit("tools/call", name, "approval-consumed", ref)
            except AuditError:
                self._note_failure()
                return error_catalog.tool_error("audit unavailable", error_catalog.SERVICE_UNAVAILABLE)
        try:
            if name == "api_read" and args.get("provider") == "diagnosis":
                from .diagnosis_targets import authorized_probes
                from .triage_results import actor_context

                def allowed_probe(legacy_name):
                    probe = self.registry.get(legacy_name)
                    return (probe is not None and probe.read_only and probe.approval_class is None
                            and self._available(legacy_name, probe))

                actor = safe_identity(self.identity)
                with authorized_probes(allowed_probe), actor_context(actor if actor == self.identity else None):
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
                elif (self.invocation_policy is not None and binding is not None
                      and binding.id in {"compose.compose_apply_stack", "compose.compose_update_service", "compose.compose_change_service_running", "compose.compose_restart_service", "compose.compose_remove_stack"}
                      and policy_request.target and policy_request.target.startswith("remote-compose:")):
                    from .policy_runtime import PolicyStateError
                    from .host_client import _file_expected_target, _host_exec_pinned_agent
                    current_request = self.invocation_policy.request(binding, parameters)
                    if (current_request != policy_request
                            or self.invocation_policy.adapter.decide(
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
        except (ProxmoxAdminError, DockerError, GiteaError) as exc:
            # Only explicitly classified, fixed-message REST errors receive a
            # canonical code here; other provider error meanings need review.
            from .rest_provider import RestError
            if isinstance(exc, RestError) and exc.error_code:
                self._audit("tools/call", name, "error", {**(ref or {}), "error_code": exc.error_code})
                return error_catalog.tool_error(str(exc), exc.error_code)
            from .host_client import HostClientError
            from .host_error_catalog import classify_host_error
            if isinstance(exc, HostClientError):
                code, details = classify_host_error(str(exc))
                self._audit("tools/call", name, "error", {**(ref or {}), "error_code": code,
                                                         "error_reason": details["reason"]})
                return error_catalog.tool_error(str(exc), code, details=details)
            self._audit("tools/call", name, "error", ref)
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        except Exception:  # noqa: BLE001 - never leak internals to the client
            self._audit("tools/call", name, "error", {**(ref or {}), "error_code": error_catalog.UNKNOWN_ERROR})
            return error_catalog.tool_error("tool failed", error_catalog.UNKNOWN_ERROR)
        # The action has run. If the completion record fails, the result is withheld
        # (fail closed towards the client), but the effect cannot be undone.
        try:
            self._emit("tools/call", name, "ok", ref)
        except AuditError:
            self._note_failure()
            return error_catalog.tool_error("audit unavailable", error_catalog.UNKNOWN_OUTCOME)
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
        return {"isError": False, "content": [{"type": "text", "text": text}]}

    def invoke_operator(self, operation_id: str, parameters: dict) -> dict[str, Any] | None:
        """Trusted direct Web action after existing account/CSRF validation.

        Public MCP callers cannot set the deliberate-consent flag. Resolve
        the canonical binding from this admitted registry, never a caller
        supplied Binding object.
        """
        from .policy_runtime import Role
        if self.invocation_policy is None or self.invocation_policy.actor.role is not Role.OPERATOR:
            return None
        candidates = [b for b in self.operation_bindings.values() if b.id == operation_id]
        if len(candidates) != 1:
            return None
        binding = candidates[0]
        return self._call_registered(binding.legacy_name,binding.canonical(parameters),
            binding=binding,parameters=parameters,operator_deliberate=True)

    def resume_semantic_approval(self, job_id: str) -> dict[str, Any] | None:
        """Trusted continuation worker entry, not a public MCP operation.

        The caller must route to the original authenticated actor's current
        context. Revalidate admission, target, original args and current policy;
        never replay a consumed or uncertain operation.
        """
        if self.invocation_policy is None or self.semantic_approval_queue is None:
            return None
        queue = self.semantic_approval_queue
        actor = self.invocation_policy.actor
        item = queue.claim(actor, job_id)
        if item is None:
            return None
        from .secret_mask import begin, end, mask_payload
        scope = begin()
        result = None
        try:
            candidates = [b for b in self.operation_bindings.values()
                          if b.id == item.receipt.request.operation_id]
            if len(candidates) != 1:
                return None
            binding = candidates[0]
            result = self._call_registered(
                binding.legacy_name, binding.canonical(item.parameters), binding=binding,
                parameters=item.parameters, consumed_approval=item.receipt)
            return mask_payload(result)
        finally:
            end(scope)
            queue.finish(actor, job_id, success=result is not None and not result.get("isError", True))

    def _read_line(self, stdin: IO[str]) -> tuple[str, str] | None:
        """Read one line with bounded memory. Returns (kind, text); None at EOF.

        kind is "line", "oversized" (rest of the line discarded in chunks) or
        "incomplete" (EOF without trailing newline; never executed).
        """
        chunk = stdin.readline(MAX_LINE_BYTES + 1)
        if not chunk:
            return None
        if chunk.endswith("\n"):
            return ("line", chunk) if len(chunk.encode("utf-8", "replace")) <= MAX_LINE_BYTES + 1 else ("oversized", "")
        if len(chunk) > MAX_LINE_BYTES:
            while chunk and not chunk.endswith("\n"):
                chunk = stdin.readline(_CHUNK)
            return ("oversized", "")
        return ("incomplete", "")

    def serve(self, stdin: IO[str], stdout: IO[str]) -> None:
        while True:
            got = self._read_line(stdin)
            if got is None:
                return
            kind, line = got
            resp: dict[str, Any] | None
            if kind == "oversized":
                self._audit("input", AUDIT_NONE, "too-large")
                resp = self._error(None, ERR_INVALID_REQUEST, "request too large")
            elif kind == "incomplete":
                self._audit("input", AUDIT_NONE, "incomplete")
                resp = self._error(None, ERR_PARSE, "parse error")
            elif not line.strip():
                continue
            else:
                try:
                    line.encode("utf-8")  # lone surrogates = undecodable input bytes
                    request = json.loads(line)
                    params = request.get("params", {}) if isinstance(request, dict) else {}
                    metadata = params.get("_meta", {}) if isinstance(params, dict) else {}
                    progress_token = metadata.get("progressToken") if isinstance(metadata, dict) else None
                    arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
                    if (isinstance(request, dict) and request.get("method") == "tools/call"
                            and isinstance(arguments, dict) and arguments.get("operation") == "infrascan.snapshot"
                            and type(progress_token) in (str, int)):
                        from .web_progress import observe
                        from .secret_mask import mask_payload
                        sequence = 0
                        def report(event):
                            nonlocal sequence
                            sequence += 1
                            stdout.write(json.dumps({"jsonrpc":"2.0","method":"notifications/progress",
                                "params":{"progressToken":progress_token,"progress":sequence,
                                          "message":json.dumps(mask_payload(event))}}) + "\n")
                            stdout.flush()
                        with observe(report):
                            resp = self.handle(request)
                    else:
                        resp = self.handle(request)
                except (ValueError, RecursionError):  # UnicodeEncodeError is a ValueError
                    self._audit("input", AUDIT_NONE, "parse-error")
                    resp = self._error(None, ERR_PARSE, "parse error")
            if resp is not None:
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()


def configured_registry(env, *, legacy=False):
    """Expose exactly the modules connected by configuration, not every adapter."""
    from .api_tools import configured_api_providers, legacy_proxmox_configured
    from .docker import DOCKER_TARGETS_ENV, read_docker_targets
    from .docker_tools import docker_tools
    from .proxmox import configured_proxmox_targets
    from .targets import target_tool

    named_proxmox = bool(env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG"))
    proxmox_targets = configured_proxmox_targets(env) if named_proxmox else None
    existing = REGISTRY if legacy else {name: REGISTRY[name] for name in LOCAL_TOOLS}
    registry = {}
    for name, tool in existing.items():
        if not name.startswith("proxmox_"):
            registry[name] = tool
        elif named_proxmox:
            if proxmox_targets:
                registry[name] = target_tool(tool, "proxmox", proxmox_targets)
        elif legacy_proxmox_configured(env):
            registry[name] = tool

    named_docker = bool(env.get(DOCKER_TARGETS_ENV))
    docker_targets = read_docker_targets(env) if named_docker else None
    if not legacy and docker_targets:
        compose_targets = {k: v for k, v in docker_targets.items() if v.get("compose_project")}
        for tool in docker_tools(Tool, compose_enabled=bool(compose_targets)):
            targets = compose_targets if tool.name.startswith("compose_") else docker_targets
            if tool.name.startswith("compose_"):
                if tool.name not in {"compose_stack_status", "compose_list_services", "compose_service_detail", "compose_apply_stack", "compose_update_service", "compose_change_service_running", "compose_restart_service", "compose_remove_stack"}:
                    targets = {name: cfg for name, cfg in targets.items() if "host" not in cfg}
            else:
                targets = {name: cfg for name, cfg in targets.items() if "host" not in cfg}
            if tool.name == "compose_update_service":
                targets = {name: cfg for name, cfg in targets.items()
                           if (cfg.get("socket") or cfg.get("host")) and cfg.get("compose_file")}
            if targets:
                registered = target_tool(tool, "docker", targets)
                if tool.name in {"compose_apply_stack", "compose_update_service", "compose_change_service_running", "compose_restart_service", "compose_remove_stack"}:
                    import hashlib
                    from dataclasses import replace
                    schema = dict(registered.input_schema)
                    props = dict(schema["properties"])
                    selector = dict(props["target"])
                    selector["x-compose-target-digests"] = {
                        name: hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                        for name, cfg in targets.items() if "host" in cfg}
                    props["target"] = selector
                    schema["properties"] = props
                    registered = replace(registered, input_schema=schema)
                registry[tool.name] = registered
    elif not legacy and not named_docker and env.get("HOMELAB_COMMANDER_DOCKER_SOCKET"):
        registry.update({tool.name: tool for tool in docker_tools(
            Tool, compose_enabled=bool(env.get("HOMELAB_COMMANDER_COMPOSE_PROJECT"))
        ) if tool.name != "compose_update_service" or env.get("HOMELAB_COMMANDER_COMPOSE_FILE")})
    if not legacy:
        # Advertise only aliases in the existing managed-host catalog.
        from .host_client import _outbound_catalog, _managed_profiles, HostClientError
        from .structured_host import host_tool, proxmox_operation, docker_argv, docker_structured, linux_tools, routed_tool
        # Do not attempt discovery against a socket that is not present at
        # startup. Static aliases and managed profiles remain available.
        from pathlib import Path
        catalog_env = env
        socket_path = env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET")
        if socket_path and not Path(socket_path).exists():
            catalog_env = dict(env)
            catalog_env.pop("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET", None)
        try:
            rows, _ = _outbound_catalog(catalog_env, tolerate_unavailable=True)
        except HostClientError:
            rows = {}
        hosts = {name: row for name, row in rows.items()
                 if row["transport"] in {"outbound-agent", "managed-ssh"}}
        for alias in _managed_profiles(env):
            if alias in hosts and hosts[alias]["transport"] == "outbound-agent":
                hosts["ssh:" + alias] = {"target": alias, "transport": "managed-ssh"}
        if hosts:
            registry.update({tool.name: tool for tool in linux_tools(Tool, hosts)})
            for name in ("proxmox_guest_power", "proxmox_guest_migrate", "proxmox_guest_delete",
                         "proxmox_create_snapshot", "proxmox_rollback_snapshot", "proxmox_clone_guest",
                         "proxmox_guest_backup", "proxmox_guest_restore", "proxmox_guest_resources",
                         "proxmox_guest_rename", "proxmox_guest_startup", "proxmox_qemu_pause",
                         "proxmox_verify_clone", "proxmox_restore_status", "proxmox_task_status",
                         "proxmox_guest_config"):
                tool = REGISTRY[name]
                host = host_tool(tool, hosts, proxmox_operation(name), proxmox=True,
                                 new_guest=name == "proxmox_guest_restore")
                registry[name] = routed_tool(registry[name], host, hosts) if name in registry else host
            for tool in docker_tools(Tool):
                structured = docker_structured(tool.name)
                if structured:
                    if tool.name in {'docker_remove_network', 'docker_pull_image', 'docker_tag_image', 'docker_remove_image'}:
                        from dataclasses import replace
                        from .docker import FULL_ID
                        from .docker_images import _ID, reference_for
                        original = tool.validate_arguments
                        def safe_image_args(args, original=original, name=tool.name):
                            if not original(args):
                                return False
                            if 'network_id' in args and not FULL_ID.fullmatch(args['network_id']):
                                return False
                            if 'image_id' in args and not _ID.fullmatch(args['image_id']):
                                return False
                            if 'reference' in args:
                                try:
                                    _, digest = reference_for(args['reference'])
                                    if name == 'docker_tag_image' and digest:
                                        return False
                                except Exception:
                                    return False
                            return True
                        tool = replace(tool, validate_arguments=safe_image_args)
                    if tool.name == 'docker_remove_volume':
                        from dataclasses import replace
                        from .docker import CONTAINER
                        original = tool.validate_arguments
                        tool = replace(tool, validate_arguments=lambda args, original=original: original(args)
                                       and CONTAINER.fullmatch(args['name']) is not None)
                    host = host_tool(tool, hosts, structured)
                    registry[tool.name] = routed_tool(registry[tool.name], host, hosts) if tool.name in registry else host
                for verb in ("start", "stop", "restart", "pause", "unpause"):
                    if tool.name == f"docker_{verb}_container":
                        host = host_tool(tool, hosts, docker_argv(verb))
                        registry[tool.name] = routed_tool(registry[tool.name], host, hosts) if tool.name in registry else host
    if not legacy:
        has_proxmox = bool(proxmox_targets) if named_proxmox else legacy_proxmox_configured(env)
        has_docker = bool(docker_targets) if named_docker else bool(env.get("HOMELAB_COMMANDER_DOCKER_SOCKET"))
        from .infrascan import profile_sources_configured
        providers = configured_api_providers(env, infrastructure=has_proxmox or has_docker or profile_sources_configured(env))
        if providers:
            from .api_tools import api_tools

            registry.update({tool.name: tool for tool in api_tools(Tool, providers)})
    return registry


def main(*, runtime=None, actor=None, resume_job=None) -> int:
    env = os.environ
    try:
        from .webhook_defaults import configure as configure_webhooks
        configure_webhooks(env)
    except (OSError, ValueError):
        print("homelab-commander: default webhook state unavailable", file=sys.stderr)
        return 2
    if runtime is None and actor is None and resume_job is None:
        from .policy_startup import from_environment, LOCAL_STDIO
        try:
            runtime = from_environment(env)
            actor = LOCAL_STDIO if runtime is not None else None
        except (OSError, ValueError):
            print("homelab-commander: policy state unavailable", file=sys.stderr)
            return 2
    if (runtime is None) != (actor is None) or (resume_job is not None and runtime is None):
        print("homelab-commander: incomplete trusted runtime policy context", file=sys.stderr)
        return 2
    legacy = any(key in env for key in LEGACY_OPTIONS)
    try:
        policy = load_policy(env.get("HOMELAB_COMMANDER_POLICY")) if legacy else None
    except PolicyError as exc:
        print(f"homelab-commander: refusing to start: {exc}", file=sys.stderr)
        return 2
    identity = (env.get("HOMELAB_COMMANDER_IDENTITY") or None) if legacy else "local-operator"
    try:
        if legacy or "HOMELAB_COMMANDER_AUDIT_FILE" in env or "HOMELAB_COMMANDER_AUDIT_STDERR" in env:
            sink = sink_from_env(env)
        else:
            sink = StreamSink(sys.stderr)
    except AuditConfigError as exc:
        print(f"homelab-commander: refusing to start: {exc}", file=sys.stderr)
        return 2
    try:
        approvals = store_from_env(env) if legacy else None
    except ApprovalError as exc:
        print(f"homelab-commander: refusing to start: {exc}", file=sys.stderr)
        sink.close()
        return 2
    from .proxmox import ProxmoxError
    from .rest_provider import RestError
    from .targets import TargetConfigError

    try:
        registry = configured_registry(env, legacy=legacy)
    except (RestError, TargetConfigError, ProxmoxError, GiteaError, DockerError):
        print("homelab-commander: refusing to start: invalid configured targets", file=sys.stderr)
        sink.close()
        return 2
    kwargs = {}
    if runtime is not None:
        kwargs = {"invocation_policy": runtime.bind(actor, env),
                  "semantic_approval_queue": runtime.queue}
        if not legacy:
            identity = actor.identity
    if legacy:
        server = Server(policy, identity, registry=registry, audit=sink, approvals=approvals, **kwargs)
    else:
        server = Server(None, identity, registry=registry, audit=sink,
                        local_tools=frozenset(registry),
                        local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only),
                        **kwargs)
    try:
        server.record_lifecycle("start")
    except AuditError:
        print("homelab-commander: refusing to start: audit sink not writable", file=sys.stderr)
        sink.close()
        return 2
    # Invalid UTF-8 must neither crash the loop nor be silently repaired: undecodable bytes
    # become lone surrogates, which serve() rejects as a parse error before JSON parsing.
    sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")  # type: ignore[attr-defined]
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    try:
        if resume_job is not None:
            result = server.resume_semantic_approval(resume_job)
            if result is None:
                return 1
            print(json.dumps(result), flush=True)
            return 1 if result.get("isError", True) else 0
        server.serve(sys.stdin, sys.stdout)
    finally:
        server._audit("server", AUDIT_NONE, "stop")
        sink.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
