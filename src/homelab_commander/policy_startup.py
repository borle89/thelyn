"""Shared CE runtime binding, used only by trusted startup orchestration.

Core and Web open the same configured
operator-managed state directory; actor context is passed by authenticated
server code, never external request labels.
"""
from __future__ import annotations

import json
from pathlib import Path
import os

from .policy_resolver import configured_resolver, host_alias_resolver
from .policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from .semantic_approvals import SemanticApprovalQueue


_CHILD_CONTEXT = "_COMMANDER_POLICY_CHILD_CONTEXT"
STATE_ENV = "HOMELAB_COMMANDER_POLICY_STATE_DIR"
CE_OPERATOR = Actor("ce-operator:1", Role.OPERATOR)
LEGACY_HTTP = Actor("legacy-http-client", Role.EXTERNAL)
LOCAL_STDIO = Actor("local-stdio-client", Role.EXTERNAL)


def from_environment(environ=None, *, web=False):
    """Use one explicitly shared persistent state, or standalone Web account state."""
    env = os.environ if environ is None else environ
    directory = env.get(STATE_ENV)
    if not directory and web and env.get("HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR"):
        directory = Path(env["HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR"]) / "policy"
    if not directory:
        return None
    if not Path(directory).is_absolute():
        raise ValueError("policy state directory must be absolute")
    return PolicyRuntime(directory)


class PolicyRuntime:
    def __init__(self, directory: str | Path, *, clock=None):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        args = {} if clock is None else {"clock": clock}
        self.store = PolicyStore(self.directory / "policy.sqlite3", **args)
        self.queue = SemanticApprovalQueue(self.directory / "approvals.sqlite3", **args)
        from .ai_clients import AiClients
        self.clients = AiClients(self.directory / "ai-clients.sqlite3")

    def bind(self, actor: Actor, environ=None, *, resolve=None) -> InvocationPolicy:
        env = os.environ if environ is None else environ
        if resolve is None:
            host = host_alias_resolver(env)
            dynamic = {f"host-agent.{name}":host for name in (
                "health", "service_status", "host_logs", "guest_logs",
                "observation_start", "observation_events", "host_exec", "guest_exec",
                "file_read", "file_write", "package_check", "package_candidates", "package_job", "package_job_status")}
            dynamic.update({f"diagnosis.{name}": host for name in ("linux_host", "linux_service", "linux_guest")})
            dynamic["ssh.test"] = host
            from .policy_resolver import enrolled_agent_resolver
            agent = enrolled_agent_resolver(env)
            dynamic.update({f"host-agent.{name}": agent for name in ("update", "update_status")})
            resolve = configured_resolver(dynamic=dynamic)
        return InvocationPolicy(DecisionAdapter(self.store), actor, resolve)

    def web_kwargs(self, operator: Actor, environ=None, *, resolve=None, continue_job=None, manage_clients=False):
        """Pass only after existing Web account authentication is configured.

        The Web factory's existing _require_operator and CSRF checks still
        guard every request. CE's trusted single account id is supplied by
        startup; it is not a request username or public credential.
        """
        from .web_policy import PolicyPages
        if operator.role is not Role.OPERATOR:
            raise ValueError("operator identity required")
        result = {"invocation_policy":self.bind(operator,environ,resolve=resolve),
                  "policy_pages":PolicyPages(self.store,self.queue,operator,continue_job=continue_job,client_registry=self.clients)}
        if manage_clients:
            from .web_ai_clients import AiClientPages, endpoint_defaults
            result["ai_client_pages"] = AiClientPages(self.clients,operator,defaults=endpoint_defaults(
                os.environ if environ is None else environ))
        return result

    def tune_operator(self, operator, environ=None):
        """Wire the existing deliberate Compose update dispatcher if configured."""
        from .api_tools import bindings
        from .audit import StreamSink, sink_from_env
        from .server import Server, configured_registry, LEGACY_OPTIONS
        from .tune_apply_jobs import TuneApplyJobs, OPERATION
        import sys

        env = dict(os.environ if environ is None else environ)
        if any(key in env for key in LEGACY_OPTIONS):
            # Preserve the old v1 grant behavior instead of constructing a
            # second, less restrictive dispatcher for legacy installations.
            return None, None
        registry = configured_registry(env)
        if ("operation_execute", OPERATION) not in bindings(registry):
            return None, None
        if not env.get("HOMELAB_COMMANDER_AUDIT_FILE") and env.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE"):
            env["HOMELAB_COMMANDER_AUDIT_FILE"] = env["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]
        sink = (sink_from_env(env) if ("HOMELAB_COMMANDER_AUDIT_FILE" in env or
                                      "HOMELAB_COMMANDER_AUDIT_STDERR" in env)
                else StreamSink(sys.stderr))
        try:
            server = Server(None, operator.identity, registry=registry, audit=sink,
                            local_tools=frozenset(registry),
                            local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only),
                            invocation_policy=self.bind(operator,env),
                            semantic_approval_queue=self.queue)
            jobs = TuneApplyJobs.for_operator_server(self.directory / "tune-apply.sqlite3", server)
            return jobs, sink
        except BaseException:
            sink.close()
            raise

    def tune_package_operator(self, operator, environ=None):
        """Use the same trusted central operator invocation for native host package jobs."""
        from .api_tools import bindings
        from .audit import StreamSink, sink_from_env
        from .server import Server, configured_registry, LEGACY_OPTIONS
        import sys

        env = dict(os.environ if environ is None else environ)
        if any(key in env for key in LEGACY_OPTIONS):
            return None, None
        registry = configured_registry(env)
        if (not env.get("HOMELAB_COMMANDER_SSH_STATE") and
                ("operation_job", "host-agent.package_job") not in bindings(registry)):
            return None, None
        if not env.get("HOMELAB_COMMANDER_AUDIT_FILE") and env.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE"):
            env["HOMELAB_COMMANDER_AUDIT_FILE"] = env["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]
        sink = (sink_from_env(env) if ("HOMELAB_COMMANDER_AUDIT_FILE" in env or
                                      "HOMELAB_COMMANDER_AUDIT_STDERR" in env)
                else StreamSink(sys.stderr))
        try:
            from .web_tune import start_package_job
            def invoke(target, job, mode, names):
                current = configured_registry(env)
                server = Server(None, operator.identity, registry=current, audit=sink,
                                local_tools=frozenset(current),
                                local_writes=frozenset(name for name, tool in current.items() if not tool.read_only),
                                invocation_policy=self.bind(operator, env),
                                semantic_approval_queue=self.queue)
                return start_package_job(server, target, job, mode, names)
            return invoke, sink
        except BaseException:
            sink.close()
            raise

    def triage_operator(self, operator, environ=None):
        """Use the existing central-policy operator path for explicit manual diagnoses."""
        from .api_tools import bindings
        from .audit import StreamSink, sink_from_env
        from .server import Server, configured_registry, LEGACY_OPTIONS
        from .web_triage import MANUAL_PROBES
        import json
        import sys

        env = dict(os.environ if environ is None else environ)
        if any(key in env for key in LEGACY_OPTIONS):
            return None, None
        registry = configured_registry(env)
        allowed = {"diagnosis." + name for name in MANUAL_PROBES} | {"diagnosis.result", "diagnosis.history"}
        if not any(("operation_query", operation) in bindings(registry) for operation in allowed):
            return None, None
        if not env.get("HOMELAB_COMMANDER_AUDIT_FILE") and env.get("HOMELAB_COMMANDER_WEB_AUDIT_FILE"):
            env["HOMELAB_COMMANDER_AUDIT_FILE"] = env["HOMELAB_COMMANDER_WEB_AUDIT_FILE"]
        sink = (sink_from_env(env) if ("HOMELAB_COMMANDER_AUDIT_FILE" in env or
                                      "HOMELAB_COMMANDER_AUDIT_STDERR" in env)
                else StreamSink(sys.stderr))
        try:
            server = Server(None, operator.identity, registry=registry, audit=sink,
                            local_tools=frozenset(registry),
                            local_writes=frozenset(name for name, tool in registry.items() if not tool.read_only),
                            invocation_policy=self.bind(operator,env),
                            semantic_approval_queue=self.queue)

            def decode(response):
                if not isinstance(response,dict) or response.get("isError") is not False:
                    raise ValueError("Diagnosis not confirmed")
                payload = json.loads(response["content"][0]["text"])
                if not isinstance(payload,dict):
                    raise ValueError("Diagnosis response unavailable")
                return payload

            def catalog():
                response = server._call({"name":"operation_discover","arguments":{}})
                return decode(response)

            def read(args):
                operation = args.get("operation")
                parameters = args.get("parameters")
                if operation not in allowed or not isinstance(parameters,dict):
                    raise ValueError("Unknown manual diagnostic operation")
                return decode(server.invoke_operator(operation, parameters))

            return (catalog, read), sink
        except BaseException:
            sink.close()
            raise

    def core_update_operator(self, operator, environ=None):
        """Use the same central deliberate operator path as existing update submission."""
        from .api_tools import bindings
        from .audit import StreamSink, sink_from_env
        from .server import Server, configured_registry, LEGACY_OPTIONS
        from . import public_update
        import json, sys
        env=dict(os.environ if environ is None else environ)
        if any(key in env for key in LEGACY_OPTIONS) or not public_update.configured(env):
            return None, None
        registry=configured_registry(env)
        if ("operation_job","self-update.submit") not in bindings(registry):
            return None,None
        sink=(sink_from_env(env) if ("HOMELAB_COMMANDER_AUDIT_FILE" in env or
                                    "HOMELAB_COMMANDER_AUDIT_STDERR" in env) else StreamSink(sys.stderr))
        def submit(channel, version):
            selected, tag=public_update.selected(env,channel,version)
            release=public_update.evidence(tag,expected_channel=selected)
            # Standard CE updates both package flavors, legacy updates the running flavor.
            component="http" if (env.get("HOMELAB_COMMANDER_SELF_UPDATE_MODE")==public_update.STANDARD
                                  or env.get("HOMELAB_COMMANDER_RUNNING_IMAGE","").endswith("-https")) else "core"
            current=configured_registry(env)
            server=Server(None,operator.identity,registry=current,audit=sink,
                          local_tools=frozenset(current),local_writes=frozenset(name for name,tool in current.items() if not tool.read_only),
                          invocation_policy=self.bind(operator,env),semantic_approval_queue=self.queue)
            response=server.invoke_operator("self-update.submit",{"digest":release[component]["digest"]})
            if not isinstance(response,dict) or response.get("isError") is not False:
                raise ValueError("Update submission unavailable")
            return json.loads(response["content"][0]["text"])
        return submit,sink

    def child_env(self, base, actor: Actor, *, resume_job: str | None = None, registered_client=False):
        """Trusted parent-to-child startup context, never a public MCP parameter."""
        env = dict(base)
        env.pop(_CHILD_CONTEXT, None)
        env[_CHILD_CONTEXT] = json.dumps({
            "directory":str(self.directory),"identity":actor.identity,
            "role":actor.role.value,"resume_job":resume_job,
            "registered_client":registered_client}, ensure_ascii=True)
        return env


def child_context(environ):
    """Consume the private launcher descriptor; ordinary Core start ignores it."""
    raw = environ.pop(_CHILD_CONTEXT, None)
    if not raw:
        raise ValueError("trusted policy startup context required")
    data = json.loads(raw)
    if set(data) != {"directory","identity","role","resume_job","registered_client"} or type(data["registered_client"]) is not bool:
        raise ValueError("invalid policy startup context")
    if data["resume_job"] is not None and (not isinstance(data["resume_job"],str)
            or len(data["resume_job"]) != 32
            or any(c not in "0123456789abcdef" for c in data["resume_job"])):
        raise ValueError("invalid continuation job")
    runtime=PolicyRuntime(data["directory"])
    actor=Actor(data["identity"],Role(data["role"]))
    if data["registered_client"] and not runtime.clients.active(actor):
        raise ValueError("registered client is revoked or unavailable")
    return runtime,actor,data["resume_job"]
