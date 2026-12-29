"""Build a Docker create request and verify daemon evidence, independently of transport."""
from dataclasses import dataclass
import re

from .docker import CONTAINER, FULL_ID, DockerError


@dataclass
class CreationPlan:
    name: str
    image_id: str
    volume: str | None
    destination: str | None
    read_only: bool
    command: list | None
    environment: dict | None
    restart_policy: str | None
    healthcheck: dict | None
    selected_network: dict | None
    selected_volume: dict | None
    extra_mounts: list
    requested_ports: dict
    payload: dict


def prepare_creation(name, image_id, *, resolve_network, resolve_volume, network=None, volume=None,
                     destination=None, read_only=False, command=None, environment=None,
                     restart_policy=None, ports=None, volumes=None, healthcheck=None):
    """Validate and resolve the requested resources, without a create write."""
    if not isinstance(name, str) or not CONTAINER.fullmatch(name):
        raise DockerError("Invalid container name")
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise DockerError("Select an exact local image ID")
    if ((volume is None) != (destination is None) or type(read_only) is not bool
            or (read_only and volume is None)):
        raise DockerError("Provide the volume and its container destination together")
    if destination is not None and (
        not isinstance(destination, str) or not destination.startswith("/")
        or any(part in {"", ".", ".."} for part in destination[1:].split("/"))
        or any(ord(char) < 32 for char in destination)
    ):
        raise DockerError("Invalid container mount destination")
    selected_network = resolve_network(network) if network is not None else None
    if selected_network and selected_network.get("Driver") in ("host", "null"):
        raise DockerError("Select a regular Docker network, not host or none mode")
    selected_volume = resolve_volume(volume) if volume is not None else None
    host_config = {}
    payload = {"Image": image_id}
    if command is not None:
        if not isinstance(command, list) or not all(isinstance(arg, str) and chr(0) not in arg for arg in command):
            raise DockerError("Container command must be a list of strings")
        payload["Cmd"] = command
    if environment is not None:
        if not isinstance(environment, dict) or any(
            not isinstance(key, str) or not key or "=" in key or chr(0) in key
            or not isinstance(value, str) or chr(0) in value
            for key, value in environment.items()
        ):
            raise DockerError("Invalid container environment")
        payload["Env"] = [f"{key}={value}" for key, value in sorted(environment.items())]
    if restart_policy is not None:
        if restart_policy not in ("no", "on-failure", "always", "unless-stopped"):
            raise DockerError("Invalid Docker restart policy")
        host_config["RestartPolicy"] = {"Name": restart_policy}
    requested_ports = {}
    if ports is not None:
        if not isinstance(ports, list):
            raise DockerError("Invalid Docker port bindings")
        for binding in ports:
            if not isinstance(binding, dict) or set(binding) - {"container", "host", "protocol", "ip"}:
                raise DockerError("Invalid Docker port binding")
            inside, outside = binding.get("container"), binding.get("host")
            protocol, ip = binding.get("protocol", "tcp"), binding.get("ip", "")
            if (type(inside) is not int or not 1 <= inside <= 65535
                    or type(outside) is not int or not 1 <= outside <= 65535
                    or protocol not in ("tcp", "udp", "sctp") or not isinstance(ip, str)):
                raise DockerError("Invalid Docker port binding")
            if ip:
                import ipaddress
                try:
                    ip = str(ipaddress.ip_address(ip))
                except ValueError:
                    raise DockerError("Invalid Docker bind address") from None
            requested_ports.setdefault(f"{inside}/{protocol}", []).append(
                {"HostIp": ip, "HostPort": str(outside)})
        payload["ExposedPorts"] = dict.fromkeys(requested_ports, {})
        host_config["PortBindings"] = requested_ports
    if healthcheck is not None:
        if (not isinstance(healthcheck, dict) or set(healthcheck) - {"command", "interval_seconds",
                "timeout_seconds", "start_period_seconds", "retries"}):
            raise DockerError("Invalid Docker healthcheck")
        probe = healthcheck.get("command")
        if (not isinstance(probe, list) or not probe or not probe[0]
                or not all(isinstance(part, str) and chr(0) not in part for part in probe)):
            raise DockerError("Docker healthcheck requires a command list")
        settings = {"Test": ["CMD", *probe]}
        for source, key in (("interval_seconds", "Interval"), ("timeout_seconds", "Timeout"),
                            ("start_period_seconds", "StartPeriod"), ("retries", "Retries")):
            if source in healthcheck:
                value = healthcheck[source]
                if type(value) is not int or not 0 <= value <= (2**31 - 1 if source == "retries" else (2**63 - 1) // 10**9):
                    raise DockerError("Invalid Docker healthcheck setting")
                settings[key] = value if source == "retries" else value * 10**9
        payload["Healthcheck"] = settings
    extra_mounts = []
    if volumes is not None:
        if not isinstance(volumes, list):
            raise DockerError("Invalid Docker volume mounts")
        destinations = {destination} if destination is not None else set()
        for item in volumes:
            if not isinstance(item, dict) or set(item) - {"name", "destination", "read_only"}:
                raise DockerError("Invalid Docker volume mount")
            mount_path, mount_name, ro = item.get("destination"), item.get("name"), item.get("read_only", False)
            if (not isinstance(mount_path, str) or not mount_path.startswith("/")
                    or any(part in {"", ".", ".."} for part in mount_path[1:].split("/"))
                    or any(ord(char) < 32 for char in mount_path)
                    or mount_path in destinations or type(ro) is not bool):
                raise DockerError("Invalid or duplicate Docker volume mount destination")
            destinations.add(mount_path)
            extra_mounts.append((mount_name, mount_path, ro, resolve_volume(mount_name)))
    if selected_network is not None:
        network_name = selected_network["Name"]
        host_config["NetworkMode"] = network_name
        payload["NetworkingConfig"] = {"EndpointsConfig": {network_name: {"NetworkID": selected_network["Id"]}}}
    if selected_volume is not None:
        host_config["Mounts"] = [{"Type": "volume", "Source": volume, "Target": destination,
                                  "ReadOnly": read_only, "VolumeOptions": {"NoCopy": True}}]
    for mount_name, mount_path, ro, _ in extra_mounts:
        host_config.setdefault("Mounts", []).append({"Type": "volume", "Source": mount_name,
            "Target": mount_path, "ReadOnly": ro, "VolumeOptions": {"NoCopy": True}})
    if host_config:
        payload["HostConfig"] = host_config
    return CreationPlan(name, image_id, volume, destination, read_only, command, environment, restart_policy,
                        healthcheck, selected_network, selected_volume, extra_mounts, requested_ports, payload)


def verify_creation(plan, cid, *, inspect, resolve_network, resolve_volume):
    """Confirm state and requested configuration against read-back evidence."""
    name, image_id = plan.name, plan.image_id
    volume, destination, read_only = plan.volume, plan.destination, plan.read_only
    command, environment, restart_policy = plan.command, plan.environment, plan.restart_policy
    healthcheck, payload = plan.healthcheck, plan.payload
    selected_network, selected_volume = plan.selected_network, plan.selected_volume
    extra_mounts, requested_ports = plan.extra_mounts, plan.requested_ports
    if selected_network is not None:
        network_name = selected_network["Name"]
    found, raw = inspect(cid)
    if found["id"] != cid or name not in found["names"] or raw.get("Image") != image_id or found["state"] != "created" or found["running"]:
        raise DockerError("Docker container creation not verified")
    config = raw.get("Config") or {}
    spec = raw.get("HostConfig") or {}
    if requested_ports and (spec.get("PortBindings") or {}) != requested_ports:
        raise DockerError("Container created; Docker port bindings not confirmed")
    if healthcheck is not None and any(
            (config.get("Healthcheck") or {}).get(key, 0) != value
            for key, value in payload["Healthcheck"].items()
    ):
        raise DockerError("Container created; Docker healthcheck not confirmed")
    for mount_name, mount_path, ro, original in extra_mounts:
        mounts = raw.get("Mounts")
        if not isinstance(mounts, list) or not any(
            isinstance(mount, dict) and mount.get("Type") == "volume"
            and mount.get("Name") == mount_name and mount.get("Destination") == mount_path
            and mount.get("RW") is (not ro) for mount in mounts
        ):
            raise DockerError("Container created; Docker volume configuration not verified")
        current = resolve_volume(mount_name)
        if any(current.get(key) != original.get(key) for key in ("CreatedAt", "Driver", "Scope")):
            raise DockerError("Container created; Docker mounted volume identity changed")
    if command is not None and config.get("Cmd") != command:
        raise DockerError("Container created; Docker command not confirmed")
    if environment is not None and not set(payload["Env"]) <= set(config.get("Env") or ()):
        raise DockerError("Container created; Docker environment not confirmed")
    if restart_policy is not None and (spec.get("RestartPolicy") or {}).get("Name") != restart_policy:
        raise DockerError("Container created; Docker restart policy not confirmed")
    if selected_network is not None:
        spec = raw.get("HostConfig") or {}
        current_network = resolve_network(network_name)
        if (not isinstance(spec, dict) or spec.get("NetworkMode") not in {network_name, selected_network["Id"]}
                or current_network["Id"] != selected_network["Id"]):
            raise DockerError("Container created; Docker network configuration not verified")
        found["configured_network"] = network_name
    if selected_volume is not None:
        mounts = raw.get("Mounts")
        verified = isinstance(mounts, list) and any(
            type(mount) is dict and mount.get("Type") == "volume" and mount.get("Name") == volume
            and mount.get("Destination") == destination and mount.get("RW") is (not read_only) for mount in mounts
        )
        volume_after = resolve_volume(volume)
        if not verified or any(volume_after.get(k) != selected_volume.get(k) for k in ("CreatedAt", "Driver", "Scope")):
            raise DockerError("Container created; Docker volume configuration not verified")
        found["configured_volume"] = {"name": volume, "destination": destination, "read_only": read_only}
    return found
