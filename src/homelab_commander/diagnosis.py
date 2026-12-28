"""Read-only, evidence-based diagnosis for configured services."""

from .compose import Compose, SERVICE_NAME
from .docker import DOCKER_TARGETS_ENV, Docker, DockerError, read_docker_targets
from .docker_images import engine_info
from . import gitea, host_client, proxmox
from .diagnosis_targets import (
    _allowed, _permission, docker_engine, gitea_api, http_check, linux, load_endpoints,
    member_endpoint, observation, outbound, proxmox_api, rest_endpoints, unavailable,
    webhook_endpoints,
)
from .targets import select_target, target_context
from . import triage_results, diagnosis_dns



def _report(target, service, checks, sample, *, system="compose"):
    failure = next((check for check in checks if check["status"] == "failing"), None)
    if failure and failure["check"] == "service" and system == "compose":
        next_step = "Confirm whether the observed stopped or non-running replicas are intended."
    elif failure and failure["check"] == "service" and system == "linux_service":
        next_step = "Confirm whether the reported systemd unit state is intended, then review its available journal evidence."
    elif failure:
        next_step = {
            "health": "Review the reported health status. No cause has been established.",
            "api": "Check the configured API permissions and the reported response.",
            "endpoint": "Check the reported application endpoint or its access policy.",
            "guest": "Check that the configured guest transport is available in this guest.",
            "reachability": "Start with the failed transport stage reported above.",
            "update": "Review the last self-update result before starting another job.",
            "client_resolver": "Compare the direct upstream result; a client resolver failure alone does not establish a forwarding-path cause.",
            "upstream_resolver": "Review upstream reachability and resolver health from this measurement point.",
        }.get(failure["check"], "Review the first verified failure before proposing any change.")
    else:
        unknown = next((check["check"] for check in checks if check["status"] == "unknown"), None)
        next_step = {
            "engine": "Check availability of the selected Docker Engine.",
            "service": "Check whether the service is deployed in this Compose project.",
            "health": "Recheck the sampled replica's health status.",
            "logs": "Check whether Docker can currently read this replica's log stream.",
        }.get(unknown, "No failing check was observed; review the open checks above."
              if any(c["status"] in {"unknown", "not_available"} for c in checks)
              else "No failing or incomplete check was observed.")
    lines = [f"Diagnosis: {target} / {service}"]
    if sample:
        lines.append(f"Sampled replica: {sample[:12]}")
    for check in checks:
        performed = "checked" if check["checked"] else "not checked"
        lines.append(f'{check["check"]} [{check["status"]}; {performed}]: {check["evidence"]}')
    lines.append("First confirmed failure: " + (failure["evidence"] if failure else "none observed"))
    open_checks = ", ".join(check["check"] for check in checks
                            if check["status"] in {"unknown", "not_available"})
    lines.extend((f"Open checks: {open_checks or 'none'}", f"Next step: {next_step}"))
    return {"system": system, "target": target, "service": service, "report": "\n".join(lines),
            "checks": checks, "sampled_replica": sample, "first_failure": failure, "next_step": next_step}


def _compose_service(target, service, endpoint=None):
    from .web_progress import step
    checks = []
    container = None
    step("engine")

    def record(check, status, evidence, *, checked=True):
        checks.append({"check": check, "status": status, "evidence": evidence, "checked": checked})
        step(check, status)

    try:
        docker = Docker()
    except DockerError:
        record("engine", "unknown", "The configured Docker client could not be initialized.")
        docker = None
    if docker is not None and not _allowed("docker_engine_info"):
        checks.append(_permission("engine"))
    elif docker is not None:
        try:
            engine_info(docker)
        except DockerError:
            record("engine", "unknown", "Docker Engine metadata was not confirmed.")
        else:
            record("engine", "works", "Docker Engine returned its version and inventory metadata.")

    detail = None
    step("service")
    if docker is not None and not _allowed("compose_service_detail"):
        checks.append(_permission("service"))
    elif docker is not None:
        try:
            detail = Compose(docker).service_detail(service)
        except DockerError:
            record("service", "unknown", "The selected Compose service snapshot was not confirmed.")
    else:
        record("service", "not_available", "There is no usable Docker client.", checked=False)

    if detail is not None and detail["containers"]:
        replicas = detail["containers"]
        states = [item["state"] for item in replicas]
        nonrunning = sum(state not in {"running", "unknown"} for state in states)
        unknown = states.count("unknown")
        evidence = (f'{states.count("running")}/{len(states)} observed replicas running; '
                    f'{nonrunning} non-running; {unknown} unknown.')
        record("service", "failing" if nonrunning else "unknown" if unknown else "works", evidence)
        sample = next((item for item in replicas if item["state"] not in {"running", "unknown"}), replicas[0])
        container = sample["id"]
        step("health")
        if _allowed("docker_inspect_container"):
            try:
                view = docker.inspect(container)
                if view.get("id") != container:
                    raise DockerError("Container identity not confirmed")
            except DockerError:
                record("health", "unknown", "The sampled replica health could not be confirmed.")
            else:
                health = view.get("health")
                if view.get("running") is not True:
                    record("health", "not_available", "The sampled replica was not running.")
                elif health == "healthy":
                    record("health", "works", "The sampled replica reported healthy.")
                elif health == "unhealthy":
                    record("health", "failing", "The sampled replica reported unhealthy.")
                elif health == "starting":
                    record("health", "unknown", "The sampled replica health check is still starting.")
                else:
                    record("health", "not_available", "No Docker health status was reported for the sampled replica.")

        else:
            checks.append(_permission("health"))
        step("logs")
        if _allowed("docker_container_logs"):
            try:
                result = docker.logs(container, lines=20)
                if result.get("id") != container or not isinstance(result.get("logs"), str):
                    raise DockerError("Log sample identity not confirmed")
            except DockerError:
                record("logs", "unknown", "The recent log sample for the selected replica was not confirmed.")
            else:
                count = len(result["logs"].splitlines())
                record("logs", "works", f"Docker returned a bounded sample ({count} lines) for one replica; no inference from log content.")
        else:
            checks.append(_permission("logs"))
    else:
        if detail is not None:
            record("service", "unknown", "No deployed replicas were reported.")
        record("health", "not_available", "No verified replica is available to sample.", checked=False)
        record("logs", "not_available", "No verified replica is available to sample.", checked=False)

    if endpoint is not None:
        checks.append(http_check(endpoint))
    else:
        record("endpoint", "not_available", "No existing configured application probe is associated with this service.", checked=False)
    return _report(target, service, checks, container)


def diagnosis_api_operations(env, *, self_update=None, inbound=False):
    """Expose the same diagnostic report for every configured adapter family."""
    docker_targets = {}
    if env.get(DOCKER_TARGETS_ENV):
        docker_targets = read_docker_targets(env)
    elif env.get("HOMELAB_COMMANDER_DOCKER_SOCKET"):
        docker_targets = {"local": {"socket": env["HOMELAB_COMMANDER_DOCKER_SOCKET"],
                                    "compose_project": env.get("HOMELAB_COMMANDER_COMPOSE_PROJECT")}}
    compose_targets = {name: cfg for name, cfg in docker_targets.items() if cfg.get("compose_project")}
    endpoints = load_endpoints(env)
    profiles = []
    result_state = env.get(triage_results.STATE_ENV)
    store = triage_results.ResultStore(result_state) if result_state else None
    named_str = {"type": "string"}
    unit = {"type": "string"}
    guest_kind = {"type": "string", "enum": ["lxc", "qemu"]}
    guest_id = {"type": "integer", "minimum": 100, "maximum": 999999999}

    def add(name, description, targets, invoke, *, required=None, optional=None, dynamic=False):
        if not targets and not dynamic:
            return
        required, optional = required or {}, optional or {}

        def validate(args):
            if (not isinstance(args, dict) or not {"target", *required} <= set(args)
                    or set(args) - {"target", *required, *optional}
                    or not isinstance(args["target"], str)
                    or (dynamic and host_client._ALIAS.fullmatch(args["target"]) is None)
                    or (not dynamic and args["target"] not in targets)):
                return False
            if "service" in args and (not isinstance(args["service"], str)
                                      or not SERVICE_NAME.fullmatch(args["service"])):
                return False
            if "unit" in args and (not isinstance(args["unit"], str)
                                   or not host_client._UNIT.fullmatch(args["unit"])):
                return False
            if "kind" in args and args["kind"] not in ("lxc", "qemu"):
                return False
            if "vmid" in args and (type(args["vmid"]) is not int or not 100 <= args["vmid"] <= 999999999):
                return False
            return True

        def run(target, **extra):
            def probe():
                outcome = invoke(target, targets.get(target) if dynamic else targets[target], **extra)
                if isinstance(outcome, dict):  # preserve the Compose action and its evidence
                    return outcome
                subject = extra.get("unit") or (f"{extra['kind']} {extra['vmid']}" if "vmid" in extra else name)
                return _report(target, subject, outcome, None, system=name)
            return triage_results.run_manual(probe, store)

        target_schema = {"type": "string"} if dynamic else {"type": "string", "enum": sorted(targets)}
        profiles.append((name, description, run,
                         {"target": target_schema, **required}, optional, validate))

    def compose(target, cfg, service):
        with target_context("docker", select_target(compose_targets, {"target": target})):
            return _compose_service(target, service, endpoints.get(("compose", target, service)))

    add("compose_service", "Diagnose a configured Compose service, including its configured application endpoint.",
        compose_targets, compose, required={"service": named_str})
    add("docker_engine", "Diagnose one configured Docker Engine using its real read connection.",
        docker_targets, lambda target, cfg: docker_engine(cfg))

    from pathlib import Path
    state = env.get("HOMELAB_COMMANDER_SSH_STATE")
    managed = host_client._managed_profiles(env) if state and (Path(state).exists() or Path(state).is_symlink()) else {}
    links = host_client._configured_agent_links(env)
    hosts = {**host_client.configured_hosts(env), **managed, **links}
    dynamic_agents = bool(env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"))

    def linux_target(target, cfg, **kwargs):
        outbound = target in links
        if target not in hosts:
            identity = host_client._resolve_outbound(target)
            if identity is None:
                raise host_client.HostClientError("Unknown host target; use operation_discover")
            outbound = True
        return linux(target, endpoints, managed=managed, outbound_agent=outbound, **kwargs)

    add("linux_host", "Diagnose the configured Linux host and its journal when available.",
        hosts, linux_target, dynamic=dynamic_agents)
    add("linux_service", "Diagnose an existing Linux unit, logs and its configured application endpoint.",
        hosts, linux_target, required={"unit": unit}, dynamic=dynamic_agents)
    add("linux_guest", "Diagnose the read transport into an existing LXC or QEMU guest on a configured SSH host.",
        managed, lambda target, cfg, **kwargs: linux(target, endpoints, managed=managed, **kwargs),
        required={"kind": guest_kind, "vmid": guest_id}, optional={"unit": unit})

    # Keep the legacy lazy configuration contract: a bad or temporarily
    # unavailable single-target file should produce a report, not break MCP startup.
    legacy_pve = (not env.get("HOMELAB_COMMANDER_PROXMOX_TARGETS_CONFIG")
                  and env.get("HOMELAB_COMMANDER_PROXMOX_CONFIG"))
    pve_targets = {"default": None} if legacy_pve else proxmox.configured_proxmox_targets(env)

    def pve(target, cfg):
        if not _allowed("proxmox_list_guests"):
            return [_permission("reachability")]
        if cfg is None:
            try:
                cfg = proxmox.configured_proxmox_targets(env)[target]
            except (proxmox.ProxmoxError, KeyError, TypeError, ValueError):
                return [observation("configuration", "failing", "The configured Proxmox target could not be loaded.",
                                    stage="configuration"),
                        unavailable("reachability", "No usable target configuration was available for this probe.")]
        return proxmox_api(cfg)

    add("proxmox_api", "Diagnose configured Proxmox DNS, TCP, TLS, HTTP and authenticated inventory.",
        pve_targets, pve)
    add("gitea_api", "Diagnose the configured Gitea transport and authenticated API.",
        gitea.configured_gitea_targets(env), lambda target, cfg: gitea_api(cfg))
    add("rest_api", "Diagnose the HTTP reachability of a configured REST adapter without writing or sending credentials.",
        rest_endpoints(env), lambda target, cfg: [http_check(cfg, "reachability", protocol_only=True)])
    add("webhook_destination", "Diagnose the configured webhook receiver without sending an event.",
        webhook_endpoints(env), lambda target, cfg: outbound(cfg))
    add("http_service", "Diagnose a named HTTP(S) service using its configured endpoint.",
        {key[1]: value for key, value in endpoints.items() if key[0] == "http"},
        lambda target, cfg: [http_check(cfg, "reachability")])

    def commander(target, cfg):
        checks = [observation("reachability", "works", "This read-only request completed in the Thelyn core.",
                              reachable=True, stage="mcp")]
        external = endpoints.get(("commander", "local"))
        if external is not None:
            checks.append(http_check(external, "endpoint", protocol_only=True))
        else:
            checks.append(unavailable("endpoint", "No separate Thelyn endpoint is configured for a second transport check."))
        if self_update:
            status = next((op[2] for op in self_update.get("read", ()) if op[0] == "status"), None)
            if status is not None and _allowed("api_read"):
                try:
                    value = status()["status"]
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    checks.append(observation("update", "unknown", "Self-update status could not be read."))
                else:
                    if value in {"healthy", "idle", "queued", "running", "rolled_back", "rollback_failed", "failed_before_switch"}:
                        checks.append(observation("update", "failing" if value in {"rollback_failed", "failed_before_switch"}
                                                  else "unknown" if value in {"queued", "running", "rolled_back"}
                                                  else "works", f"Self-update last reported {value}."))
        return checks

    add("commander", "Diagnose Thelyn's own response, configured HTTP entry point and self-update state.",
        {"local": {}}, commander)
    if inbound:
        add("webhook_ingress", "Report inbound webhook availability without sending a test event.",
            {"local": {}}, lambda target, cfg: [
                observation("core", "works", "Thelyn answered; the configured webhook adapter is enabled."),
                http_check(endpoints["commander", "local"], "reachability", protocol_only=True)
                if ("commander", "local") in endpoints else
                unavailable("reachability", "No separate ingress URL is configured; no external delivery was tested."),
            ])
    chains = diagnosis_dns.configured_chains(env)
    add("dns_chain", "Manually probe the two configured DNS resolvers from Thelyn; forwarding path remains unverified.",
        chains, lambda target, cfg: diagnosis_dns.dns_chain(cfg))
    if store is not None:
        profiles.extend(triage_results.history_operations(store, _allowed))
    return {"read": tuple(profiles)}
