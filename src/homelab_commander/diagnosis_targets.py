"""Read-only, target-bound protocol probes for Thelyn's diagnosis module."""

from contextlib import contextmanager
from contextvars import ContextVar
from http.client import HTTPException, HTTPConnection, HTTPSConnection
import json
from pathlib import Path
import re
import socket
import ssl
from urllib.parse import urlsplit

from . import gitea, host_client, proxmox
from .compose import SERVICE_NAME
from .docker import Docker, DockerError
from .docker_images import engine_info
from .rest_provider import configured_rest_providers
from .targets import target_context

ENDPOINTS_ENV = "HOMELAB_COMMANDER_DIAGNOSIS_ENDPOINTS_CONFIG"
REST_ENV = "HOMELAB_COMMANDER_REST_CONFIG"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CALLER_CAN = ContextVar("diagnosis_caller_can", default=None)


@contextmanager
def authorized_probes(available):
    """Use the caller's existing grants; do not broaden them through diagnosis."""
    token = _CALLER_CAN.set(available)
    try:
        yield
    finally:
        _CALLER_CAN.reset(token)


def _allowed(tool):
    check = _CALLER_CAN.get()
    allowed = check is None or check(tool)
    from .triage_results import note_probe
    note_probe(tool, allowed)
    return allowed


def observation(name, status, evidence, *, checked=True, **details):
    from .web_progress import step
    step(name, status)
    return {"check": name, "status": status, "evidence": evidence, "checked": checked, **details}


def unavailable(name, evidence):
    return observation(name, "not_available", evidence, checked=False)


def _permission(name):
    return unavailable(name, "The existing read permission for this check is not available.")


def _endpoint(value, *, query_allowed=False):
    if not isinstance(value, str) or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise ValueError
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.fragment or (parsed.query and not query_allowed)
            or parsed.port == 0):
        raise ValueError
    return parsed


def load_endpoints(env):
    """Optional preconfigured HTTP(S) addresses, never arbitrary call parameters."""
    if not env.get(ENDPOINTS_ENV):
        return {}
    raw = json.loads(proxmox._private_file(Path(env[ENDPOINTS_ENV]), 65536))
    if not isinstance(raw, dict):
        raise ValueError("Invalid diagnosis endpoint configuration")
    answer = {}
    for kind, members in raw.items():
        if kind not in {"http", "compose", "systemd", "commander"} or not isinstance(members, dict):
            raise ValueError("Invalid diagnosis endpoint profile")
        for key, address in members.items():
            parts = key.split("/")
            if len(parts) != (2 if kind in {"compose", "systemd"} else 1):
                raise ValueError("Invalid diagnosis endpoint key")
            if not _NAME.fullmatch(parts[0]) or (len(parts) == 2 and not (
                    SERVICE_NAME if kind == "compose" else host_client._UNIT).fullmatch(parts[1])):
                raise ValueError("Invalid diagnosis endpoint key")
            answer[kind, *parts] = _endpoint(address)
    return answer


def http_check(endpoint, name="endpoint", *, protocol_only=False):
    """Check a configured endpoint without credentials, redirects or response data."""
    from .web_progress import step
    step(name)
    link = None
    try:
        cls = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        link = cls(endpoint.hostname, endpoint.port, timeout=4)
        # Webhook URLs may have secrets in their query; do not send them in a read probe.
        link.request("HEAD", endpoint.path or "/")
        with link.getresponse() as response:
            status = response.status
    except socket.gaierror:
        return observation(name, "failing", "DNS resolution failed.", stage="dns", reachable=False)
    except ssl.SSLError:
        return observation(name, "failing", "TLS verification or negotiation failed.",
                           stage="tls", reachable=False)
    except (OSError, HTTPException, ValueError):
        return observation(name, "failing", "No HTTP response was confirmed.",
                           stage="connection_or_http", reachable=False)
    finally:
        if link is not None:
            link.close()
    details = {"stage": "http", "reachable": True, "http_status": status}
    if status in {401, 403}:
        return observation(name, "works" if protocol_only else "failing",
                           f"HTTP {status}: server reached, but this probe was not authorized.",
                           **details)
    if protocol_only:
        return observation(name, "works", f"Server responded with HTTP {status}; no delivery tested.",
                           **details)
    if 200 <= status < 300:
        return observation(name, "works", f"Configured HTTP endpoint answered with {status}.", **details)
    if status == 405:
        return observation(name, "unknown", "HTTP 405: server reached but HEAD is not supported.",
                           **details)
    return observation(name, "failing", f"Server reached but endpoint answered with HTTP {status}.",
                       **details)


def member_endpoint(endpoints, kind, target, member):
    endpoint = endpoints.get((kind, target, member))
    return (http_check(endpoint) if endpoint else
            unavailable("endpoint", "No application endpoint is configured for this service."))


def docker_engine(config):
    from .web_progress import step
    if not _allowed("docker_engine_info"):
        return [_permission("reachability")]
    step("reachability")
    with target_context("docker", config):
        try:
            client = Docker()
            engine_info(client)
        except DockerError as exc:
            status = re.fullmatch(r"Docker returned HTTP ([1-5][0-9]{2})", str(exc))
            if status:
                code = int(status[1])
                return [observation("reachability", "failing", f"Docker Engine answered HTTP {code}.",
                                    reachable=True, http_status=code)]
            return [observation("reachability", "failing", "No Docker Engine response was verified.",
                                reachable=False)]
        return [observation("reachability", "works", "Docker Engine returned version and inventory.",
                            reachable=True)]


def linux(target, endpoints, unit=None, kind=None, vmid=None, *, managed, outbound_agent=False):
    from .web_progress import step
    if not _allowed("api_read"):
        return [_permission("reachability")]
    step("reachability")
    if outbound_agent and kind is None:
        checks = []
        try:
            host_client.health(target)
        except host_client.HostClientError:
            checks.append(observation("reachability", "failing",
                                      "No authenticated outbound host-agent health response was confirmed.",
                                      stage="outbound-agent"))
        else:
            checks.append(observation("reachability", "works",
                                      "The outbound host agent returned an authenticated health response.",
                                      reachable=True, stage="outbound-agent"))
        if unit is not None:
            step("service")
            try:
                state = host_client.service_status(target, unit)
            except host_client.HostClientError:
                checks.append(unavailable("service", "No systemd state was confirmed by the outbound host agent."))
            else:
                active = state["ActiveState"]
                checks.append(observation("service", "works" if active == "active" else "failing",
                                          f"systemd reported ActiveState={active}; this is not application health.",
                                          **state))
            checks.append(member_endpoint(endpoints, "systemd", target, unit))
        checks.append(unavailable("logs", "The outbound host agent does not expose a journal sample."))
        return checks
    checks = []
    try:
        host_client.health(target)
    except host_client.HostClientError as exc:
        # Managed SSH has a concrete configured TCP endpoint, not just an SSH config alias.
        profile = managed.get(target)
        if profile is not None:
            try:
                with socket.create_connection((profile["host"], profile["port"]), timeout=4):
                    pass
            except socket.gaierror:
                reach = observation("reachability", "failing", "SSH host DNS resolution failed.",
                                    stage="dns", reachable=False)
            except OSError:
                reach = observation("reachability", "failing", "The configured SSH port did not respond.",
                                    stage="tcp", reachable=False)
            else:
                reach = observation("reachability", "failing",
                                    "TCP connected, but SSH host verification, login or the registered host response was not confirmed.",
                                    stage="ssh", tcp_reachable=True)
        else:
            reach = observation("reachability", "failing", "No authenticated SSH host-agent response was confirmed.",
                                stage="ssh")
        checks.append(reach)
        if kind is not None:
            checks.append(unavailable("guest", "Guest transport not tested because the host is not confirmed."))
        elif unit is not None:
            checks.append(unavailable("service", "Service state not read because the host is not confirmed."))
    else:
        checks.append(observation("reachability", "works", "The configured SSH transport returned an authenticated host response.",
                                  reachable=True, stage="ssh"))
        if unit is not None and kind is None:
            step("service")
            try:
                state = host_client.service_status(target, unit)
                active = state["ActiveState"]
                checks.append(observation("service", "works" if active == "active" else "failing",
                                          f"systemd reported ActiveState={active}; this is not application health.",
                                          **{key: state[key] for key in ("LoadState", "ActiveState", "SubState")
                                             if key in state}))
            except host_client.HostClientError:
                checks.append(observation("service", "unknown", "The selected systemd state was not confirmed."))
        try:
            if kind is not None:
                step("guest")
                step("logs")
                rows = host_client.guest_logs(target, kind, vmid, unit=unit, lines=20)
                checks.append(observation("guest", "works", "Read-only guest transport answered inside the selected guest.",
                                          reachable=True, stage=kind))
            elif target in managed:
                step("logs")
                rows = host_client.host_logs(target, unit=unit, lines=20)
            else:
                rows = None
        except host_client.HostClientError:
            if kind is not None:
                checks.append(observation("guest", "failing", "A response from inside the selected guest was not verified.",
                                          stage=kind))
            checks.append(observation("logs", "unknown", "No bounded journal sample could be verified."))
        else:
            if rows is None:
                checks.append(unavailable("logs", "The legacy host-agent connection has no journal operation."))
            else:
                checks.append(observation("logs", "works",
                                          f"Journal read returned {len(rows['logs'].splitlines())} lines."))
    if unit is not None and kind is None:
        checks.append(member_endpoint(endpoints, "systemd", target, unit))
    return checks


def proxmox_api(config):
    if not _allowed("proxmox_list_guests"):
        return [_permission("reachability")]
    with target_context("proxmox", config):
        transport = proxmox.connection_status()
        stage = transport["stage"]
        if transport["status"] != "responded":
            return [observation("reachability", "failing", f"No Proxmox response verified at stage {stage}.",
                                reachable=False, stage=stage)]
        code = transport["http_status"]
        checks = [observation("reachability", "works", f"Proxmox responded with HTTP {code}.",
                              reachable=True, stage="http", http_status=code)]
        try:
            rows = proxmox.cluster_guest_rows()
        except proxmox.ProxmoxHTTPError as exc:
            code = exc.status
            problem = " rejected the configured credentials or permissions." if code in {401, 403} else " returned an error."
            checks.append(observation("api", "failing", f"Authenticated Proxmox request: HTTP {code}" + problem,
                                      http_status=code))
        except proxmox.ProxmoxError:
            checks.append(observation("api", "unknown", "Authenticated Proxmox inventory was not verified."))
        else:
            checks.append(observation("api", "works", f"Authenticated Proxmox inventory returned {len(rows)} records."))
        return checks


def gitea_api(config):
    if not _allowed("api_read"):
        return [_permission("reachability")]
    endpoint = _endpoint(config["url"])
    checks = [http_check(endpoint, "reachability", protocol_only=True)]
    if not checks[0].get("reachable"):
        return checks
    with target_context("gitea", config):
        try:
            profile = gitea._get("/user")
            if not isinstance(profile, dict) or not isinstance(profile.get("login"), str):
                raise gitea.GiteaError("unexpected response")
        except gitea.GiteaError as exc:
            if str(exc) == "Gitea rejected this credential or operation":
                checks.append(observation("api", "failing", "Gitea reached, but authentication or permission was rejected."))
            else:
                checks.append(observation("api", "unknown", "Authenticated Gitea API response was not verified."))
        else:
            checks.append(observation("api", "works", "The configured Gitea API authenticated successfully."))
    return checks


def rest_endpoints(env):
    if not env.get(REST_ENV):
        return {}
    providers = configured_rest_providers(env)  # reuse validation of destinations and operations
    raw = json.loads(Path(env[REST_ENV]).read_text(encoding="utf-8"))
    return {name: _endpoint(raw[name]["url"]) for name in providers
            if raw[name].get("protocol", "rest") == "rest"}


def webhook_endpoints(env):
    from .webhook_out import ENV, _destinations

    if not env.get(ENV):
        return {}
    result = {}
    for name, cfg in _destinations(env).items():
        try:
            result[name] = _endpoint(cfg["url"], query_allowed=True)
        except (ValueError, KeyError, TypeError):
            result[name] = None  # report the declared but unusable destination
    return result


def outbound(endpoint):
    if endpoint is None:
        return [unavailable("reachability", "The configured webhook destination is invalid.")]
    return [http_check(endpoint, "reachability", protocol_only=True)]
