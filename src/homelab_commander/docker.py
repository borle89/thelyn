"""Fixed Docker operations through the operator's local Unix socket."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
from urllib.parse import urlencode, urlsplit

from .targets import current_target

DEFAULT_SOCKET = "/var/run/docker.sock"
MAX_BODY = 2 * 1024 * 1024
CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
FULL_ID = re.compile(r"[a-f0-9]{64}\Z")
STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
_LOG_CREDENTIAL = re.compile(r"(?i)(\b(?:authorization|token|password|secret|api[_-]?key)\b[\s\":=]+)[^\r\n]+")


class DockerError(RuntimeError):
    """Bounded operator-facing error without backend response bodies."""


DOCKER_TARGETS_ENV = "HOMELAB_COMMANDER_DOCKER_TARGETS_CONFIG"
_TARGET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def _absolute_path(value):
    return isinstance(value, str) and os.path.isabs(value) and "\0" not in value


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def _https_address(value):
    """Return a configured HTTPS daemon address, never a request-supplied URL."""
    try:
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None
                or any(c in value for c in "\\?#") or parsed.port == 0):
            raise ValueError
        return parsed.hostname, parsed.port
    except ValueError:
        raise DockerError("Invalid Docker target HTTPS URL") from None


def read_docker_targets(environ=None):
    """Load named Docker endpoints: mounted Unix sockets or TLS-verified HTTPS."""

    from .compose import PROJECT_NAME

    env = os.environ if environ is None else environ
    path = env.get(DOCKER_TARGETS_ENV)
    if not path:
        return {}
    if not _absolute_path(path):
        raise DockerError("Configure an absolute Docker targets JSON path")
    try:
        with open(path, encoding="utf-8") as stream:
            targets = json.load(stream, object_pairs_hook=_unique_pairs)
    except (OSError, ValueError, RecursionError):
        raise DockerError("Docker targets file unavailable or invalid") from None
    if not isinstance(targets, dict):
        raise DockerError("Docker targets must be an object")
    for name, cfg in targets.items():
        if (not _TARGET_NAME.fullmatch(name) or not isinstance(cfg, dict)
                or set(cfg) - {"socket", "url", "ca_file", "client_cert_file", "client_key_file",
                               "compose_project", "compose_rendered", "compose_file", "host", "remote_socket"}
                or sum(key in cfg for key in ("socket", "url", "host")) != 1):
            raise DockerError("Invalid Docker target configuration")
        tls_fields = {"ca_file", "client_cert_file", "client_key_file"} & cfg.keys()
        if "host" in cfg:
            if (not isinstance(cfg["host"], str)
                    or not re.fullmatch(r"(?:ssh|agent):[A-Za-z0-9][A-Za-z0-9_.-]*", cfg["host"])
                    or not _absolute_path(cfg.get("remote_socket")) or tls_fields
                    or not cfg.get("compose_project") or not _absolute_path(cfg.get("compose_file"))
                    or "compose_rendered" in cfg):
                raise DockerError("Invalid remote Docker Compose target")
        elif "remote_socket" in cfg:
            raise DockerError("Invalid remote Docker socket")
        elif "socket" in cfg:
            if not _absolute_path(cfg["socket"]) or tls_fields:
                raise DockerError("Invalid Docker target socket")
        else:
            _https_address(cfg["url"])
            if (("client_cert_file" in cfg) != ("client_key_file" in cfg)
                    or any(not _absolute_path(cfg[key]) for key in tls_fields)):
                raise DockerError("Invalid Docker target TLS settings")
        if "compose_project" in cfg and (
                not isinstance(cfg["compose_project"], str)
                or not PROJECT_NAME.fullmatch(cfg["compose_project"])):
            raise DockerError("Invalid Docker target Compose project")
        if "compose_file" in cfg and not _absolute_path(cfg["compose_file"]):
            raise DockerError("Invalid Docker target Compose path")
        if "compose_rendered" in cfg and (
                "compose_project" not in cfg or not _absolute_path(cfg["compose_rendered"])):
            raise DockerError("Invalid Docker target rendered Compose path")
    return targets


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=5)
        self.path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class Docker:
    def __init__(self, socket_path: str | None = None) -> None:
        target = current_target("docker")
        self._https = None
        self._remote = target if target and "host" in target else None
        if self._remote:
            self.socket_path = self._remote["remote_socket"]
            return
        self._tls_config = target
        if target is not None:
            self.socket_path = target.get("socket")
            if "url" in target:
                self._https = _https_address(target["url"])
                return
        else:
            self.socket_path = (socket_path if socket_path is not None else
                                os.environ.get("HOMELAB_COMMANDER_DOCKER_SOCKET", DEFAULT_SOCKET))
        if not _absolute_path(self.socket_path):
            raise DockerError("Docker socket must be an absolute local path")

    def connection(self, timeout=5):
        if self._https is None:
            conn = UnixHTTPConnection(self.socket_path)
            conn.timeout = timeout
            return conn
        cfg = self._tls_config
        try:
            context = ssl.create_default_context(cafile=cfg.get("ca_file"))
            if "client_cert_file" in cfg:
                # The cert/key are operator paths, not MCP arguments.
                context.load_cert_chain(cfg["client_cert_file"], cfg["client_key_file"],
                                        password=lambda: "")
        except (OSError, ValueError):
            raise DockerError("Docker TLS configuration unavailable or invalid") from None
        host, port = self._https
        return http.client.HTTPSConnection(host, port=port, timeout=timeout, context=context)

    def _request(self, method, path, expected, *, decode=True, payload=None):
        if self._remote:
            inspect_path = re.fullmatch(r"/containers/[a-f0-9]{64}/json", path)
            lifecycle = re.fullmatch(r"/containers/[a-f0-9]{64}/(?:start|stop|restart(?:\?t=10)?)", path)
            if payload is not None or not ((method == "GET" and (path.startswith("/containers/json?") or inspect_path))
                                           or (method == "POST" and lifecycle)):
                raise DockerError("Remote Docker request unavailable")
            from .remote_compose import engine_list
            return engine_list(self._remote, path, expected, decode, method=method)
        # Stop/restart wait for Docker's shutdown grace period.
        # Leave other operations on the short transport timeout.
        route = path.split("?", 1)[0]
        blocking = route.endswith(("/stop", "/restart")) or (
            route.startswith("/exec/") and route.endswith("/start"))
        timeout = 30 if method == "POST" and blocking else 5
        conn = self.connection(timeout)

        try:
            headers = {"Accept": "application/json"}
            encoded = None if payload is None else json.dumps(payload).encode()
            if encoded is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=encoded, headers=headers)
            with conn.getresponse() as response:
                if response.status not in expected:
                    raise DockerError(f"Docker returned HTTP {response.status}")
                raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise DockerError("Docker response too large")
            return raw if decode is None else json.loads(raw) if decode else None
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            if method == "POST":
                raise DockerError("Docker did not confirm the action; inspect before retrying") from None
            raise DockerError("Docker transport or response failed") from None
        finally:
            conn.close()

    @staticmethod
    def _summary(item):
        if not isinstance(item, dict):
            raise DockerError("Invalid Docker container")
        cid, names, state = item.get("Id"), item.get("Names"), item.get("State")
        if (not isinstance(cid, str) or not FULL_ID.fullmatch(cid)
                or not isinstance(names, list)
                or not all(isinstance(n, str) and n.startswith("/") and CONTAINER.fullmatch(n[1:])
                           for n in names)
                or not isinstance(state, str) or state not in STATES):
            raise DockerError("Invalid Docker container")
        return {"id": cid, "names": [n[1:] for n in names], "state": state}

    def list_containers(self):
        items = self._request("GET", "/containers/json?all=1", (200,))
        if not isinstance(items, list):
            raise DockerError("Invalid Docker container list")
        return [self._summary(item) for item in items]

    def _inspect(self, container):
        if not isinstance(container, str) or not CONTAINER.fullmatch(container):
            raise DockerError("Invalid container name or ID")
        item = self._request("GET", f"/containers/{container}/json", (200,))
        state = item.get("State") if isinstance(item, dict) else None
        if not isinstance(state, dict) or type(state.get("Running")) is not bool:
            raise DockerError("Invalid Docker container state")
        view = self._summary({"Id": item.get("Id"), "Names": [item.get("Name")],
                              "State": state.get("Status")})
        if container not in view["names"] and not view["id"].startswith(container):
            raise DockerError("Docker container identity mismatch")
        health = state.get("Health")
        status = health.get("Status") if isinstance(health, dict) else None
        if status not in (None, "starting", "healthy", "unhealthy"):
            status = None
        view.update(running=state["Running"], health=status)
        return view, item

    def inspect(self, container):
        return self._inspect(container)[0]

    def stats(self, container):
        current = self.inspect(container)
        cid = current["id"]
        sample = self._request("GET", f"/containers/{cid}/stats?stream=false&one-shot=true", (200,))
        if not isinstance(sample, dict) or sample.get("id") != cid:
            raise DockerError("Docker stats identity mismatch")

        def counter(*keys):
            value = sample
            for key in keys:
                if not isinstance(value, dict):
                    return None
                value = value.get(key)
            return value if type(value) is int and value >= 0 else None

        return {
            "id": cid,
            "cpu_total_ns": counter("cpu_stats", "cpu_usage", "total_usage"),
            "memory_usage_bytes": counter("memory_stats", "usage"),
            "memory_limit_bytes": counter("memory_stats", "limit"),
            "pids_current": counter("pids_stats", "current"),
        }


    def exec_container(self, container, argv):
        """Create and start one non-interactive exec in an existing container."""
        if not valid_exec_argv(argv):
            raise DockerError("Invalid Docker command arguments")
        view = self.inspect(container)
        if not view["running"]:
            raise DockerError("Docker container is not running")
        cid = view["id"]
        result = self._request("POST", f"/containers/{cid}/exec", (201,), payload={
            "Cmd": argv, "AttachStdout": True, "AttachStderr": True, "Tty": False,
        })
        eid = result.get("Id") if isinstance(result, dict) else None
        if not isinstance(eid, str) or not FULL_ID.fullmatch(eid):
            raise DockerError("Docker exec was not confirmed; inspect before retrying")
        raw = self._request("POST", f"/exec/{eid}/start", (200,), decode=None,
                            payload={"Detach": False, "Tty": False})
        status = self._request("GET", f"/exec/{eid}/json", (200,))
        if (not isinstance(status, dict) or status.get("ID") != eid or status.get("ContainerID") != cid
                or status.get("Running") is not False or type(status.get("ExitCode")) is not int):
            raise DockerError("Docker command completion not confirmed; inspect before retrying")
        stdout, stderr = _exec_streams(raw)
        return {"id": cid, "exec_id": eid, "exit_code": status["ExitCode"],
                "stdout": stdout, "stderr": stderr}

    def logs(self, container, lines=100):
        if type(lines) is not int or lines < 1:
            raise DockerError("log line count must be a positive integer")
        view, item = self._inspect(container)
        config = item.get("Config")
        if not isinstance(config, dict) or type(config.get("Tty")) is not bool:
            raise DockerError("Docker log stream type unavailable")
        path = f"/containers/{view['id']}/logs?stdout=1&stderr=1&tail={lines}"
        raw = self._request("GET", path, (200,), decode=None)
        if not isinstance(raw, bytes):
            raise DockerError("Invalid Docker log stream")
        if not config["Tty"]:
            raw = _demultiplex(raw)
        output = raw.decode("utf-8", errors="replace")
        return {"id": view["id"], "logs": _LOG_CREDENTIAL.sub(r"\1[redacted]", output)}

    def networks(self):
        return _fields(self._request("GET", "/networks", (200,)), ("Id", "Name", "Driver", "Scope"))

    def volumes(self):
        reply = self._request("GET", "/volumes", (200,))
        if not isinstance(reply, dict):
            raise DockerError("Invalid Docker volume list")
        rows = reply.get("Volumes")
        return _fields([] if rows is None else rows, ("Name", "Driver", "Scope"))

    def _network(self, network):
        if not isinstance(network, str) or not CONTAINER.fullmatch(network):
            raise DockerError("Invalid network name or ID")
        item = self._request("GET", f"/networks/{network}", (200,))
        if not isinstance(item, dict):
            raise DockerError("Invalid Docker network")
        nid, name = item.get("Id"), item.get("Name")
        if not isinstance(nid, str) or not FULL_ID.fullmatch(nid) or (
            not isinstance(name, str) or (network != name and not nid.startswith(network))
        ):
            raise DockerError("Docker network identity mismatch")
        if not isinstance(item.get("Containers"), dict):
            raise DockerError("Docker network membership unavailable")
        return item

    def inspect_network(self, network):
        item = self._network(network)
        driver, scope, internal = item.get("Driver"), item.get("Scope"), item.get("Internal")
        if (not isinstance(driver, str) or not CONTAINER.fullmatch(driver)
                or scope not in ("local", "swarm", "global") or type(internal) is not bool):
            raise DockerError("Invalid Docker network metadata")
        attached = item["Containers"]
        if not all(isinstance(cid, str) and FULL_ID.fullmatch(cid) for cid in attached):
            raise DockerError("Invalid Docker network attachment identity")
        return {"id": item["Id"], "driver": driver, "scope": scope, "internal": internal,
                "container_ids": sorted(attached)}

    def _network_name_ids(self, name):
        reply = self._request("GET", "/networks", (200,))
        if not isinstance(reply, list) or not all(isinstance(row, dict) for row in reply):
            raise DockerError("Invalid Docker network listing")
        ids = [row.get("Id") for row in reply if row.get("Name") == name]
        if not all(isinstance(nid, str) and FULL_ID.fullmatch(nid) for nid in ids):
            raise DockerError("Invalid matching Docker network ID")
        return ids

    def create_network(self, name, internal, driver="bridge"):
        if (not isinstance(name, str) or not CONTAINER.fullmatch(name)
                or name in {"host", "none", "bridge", "default"}
                or FULL_ID.fullmatch(name)):
            raise DockerError("Invalid or reserved Docker network name")
        if type(internal) is not bool or driver != "bridge":
            raise DockerError("Select bridge and a boolean internal flag")

        def verify(nid):
            obj = self._network(nid)
            if (obj["Id"] != nid or obj["Name"] != name or obj.get("Driver") != "bridge"
                    or obj.get("Scope") != "local" or obj.get("Internal") is not internal
                    or self._network_name_ids(name) != [nid]):
                raise DockerError("Docker network name collision or configuration mismatch")

        existing = self._network_name_ids(name)
        if len(existing) > 1:
            raise DockerError("Docker network name is ambiguous")
        if existing:
            nid = existing[0]
            verify(nid)
            created = False
        else:
            reply = self._request("POST", "/networks/create", (201,),
                                  payload={"Name": name, "Driver": "bridge", "Internal": internal})
            nid = reply.get("Id") if isinstance(reply, dict) else None
            if not isinstance(nid, str) or not FULL_ID.fullmatch(nid):
                raise DockerError("Docker network creation not confirmed; inspect before retrying")
            try:
                verify(nid)
            except DockerError:
                raise DockerError("Docker network created but configuration not confirmed") from None
            created = True
        return {"id": nid, "name": name, "driver": "bridge", "scope": "local",
                "internal": internal, "created": created}

    def change_network(self, network, container, action):
        if action not in ("connect", "disconnect"):
            raise DockerError("Invalid Docker network action")
        cid = self.inspect(container)["id"]
        before = self._network(network)
        nid = before["Id"]
        expected = action == "connect"
        if (cid in before["Containers"]) != expected:
            self._request("POST", f"/networks/{nid}/{action}", (200,), decode=False, payload={"Container": cid})
        after = self._network(nid)
        if after["Id"] != nid or (cid in after["Containers"]) != expected:
            raise DockerError("Docker network membership not confirmed")
        return {"network_id": nid, "container_id": cid, "attached": expected}

    def create_volume(self, name):
        if not isinstance(name, str) or not CONTAINER.fullmatch(name):
            raise DockerError("Invalid Docker volume name")
        submitted = self._request("POST", "/volumes/create", (201,), payload={"Name": name})
        if not isinstance(submitted, dict) or submitted.get("Name") != name:
            raise DockerError("Docker volume creation not confirmed")
        found = self._request("GET", f"/volumes/{name}", (200,))
        if not isinstance(found, dict) or found.get("Name") != name:
            raise DockerError("Docker volume readback not confirmed")
        return _fields([found], ("Name", "Driver", "Scope"))[0]

    def images(self):
        rows = self._request("GET", "/images/json", (200,))
        if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
            raise DockerError("Invalid Docker image list")
        return [{"Id": item["Id"],
                 "RepoTags": _strings(item.get("RepoTags")),
                 "RepoDigests": _strings(item.get("RepoDigests"))}
                for item in rows if isinstance(item.get("Id"), str)]

    def inspect_volume(self, name):
        selected = self._existing_volume(name)
        driver, scope = selected.get("Driver"), selected.get("Scope")
        if (not isinstance(driver, str) or not CONTAINER.fullmatch(driver)
                or scope not in ("local", "global")):
            raise DockerError("Invalid Docker volume metadata")
        query = urlencode({"all": "1", "filters": json.dumps({"volume": [name]})})
        records = self._request("GET", f"/containers/json?{query}", (200,))
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            raise DockerError("Invalid Docker volume attachment listing")
        ids = set()
        for row in records:
            mounts = row.get("Mounts")
            if not isinstance(mounts, list) or not all(isinstance(mount, dict) for mount in mounts):
                raise DockerError("Docker volume attachment listing incomplete")
            if not any(mount.get("Type") == "volume" and mount.get("Name") == name for mount in mounts):
                continue  # The volume filter can match a destination; confirm the source.
            cid = row.get("Id")
            if not isinstance(cid, str) or not FULL_ID.fullmatch(cid):
                raise DockerError("Invalid Docker volume attachment identity")
            ids.add(cid)
        current = self._existing_volume(name)
        if any(selected.get(key) != current.get(key) for key in ("Driver", "Scope", "CreatedAt")):
            raise DockerError("Docker volume changed during inspection")
        return {"name": name, "driver": driver, "scope": scope, "container_ids": sorted(ids)}

    def _existing_volume(self, name):
        if not isinstance(name, str) or not CONTAINER.fullmatch(name):
            raise DockerError("Invalid existing Docker volume")
        volume = self._request("GET", f"/volumes/{name}", (200,))
        if not isinstance(volume, dict) or volume.get("Name") != name:
            raise DockerError("Docker volume identity mismatch")
        return volume

    def create_container(self, name, image_id, *, network=None, volume=None, destination=None, read_only=False,
                         command=None, environment=None, restart_policy=None,
                         ports=None, volumes=None, healthcheck=None):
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
        selected_network = self._network(network) if network is not None else None
        if selected_network and selected_network.get("Driver") in ("host", "null"):
            raise DockerError("Select a regular Docker network, not host or none mode")
        selected_volume = self._existing_volume(volume) if volume is not None else None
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
                extra_mounts.append((mount_name, mount_path, ro, self._existing_volume(mount_name)))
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
        body = self._request("POST", f"/containers/create?name={name}", (201,), payload=payload)
        cid = body.get("Id") if isinstance(body, dict) else None
        if not isinstance(cid, str) or not FULL_ID.fullmatch(cid):
            raise DockerError("Docker did not confirm the new container ID")
        found, raw = self._inspect(cid)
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
            current = self._existing_volume(mount_name)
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
            current_network = self._network(network_name)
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
            volume_after = self._existing_volume(volume)
            if not verified or any(volume_after.get(k) != selected_volume.get(k) for k in ("CreatedAt", "Driver", "Scope")):
                raise DockerError("Container created; Docker volume configuration not verified")
            found["configured_volume"] = {"name": volume, "destination": destination, "read_only": read_only}
        return found

    def remove_container(self, container_id):
        """Remove exactly one stopped container, preserving all volumes."""
        if not isinstance(container_id, str) or not FULL_ID.fullmatch(container_id):
            raise DockerError("Select the full Docker container ID")
        found = self.inspect(container_id)
        if found["id"] != container_id or found["running"] or found["state"] not in {"created", "exited", "dead"}:
            raise DockerError("Docker container must be stopped before removal")
        try:
            self._request("DELETE", f"/containers/{container_id}?force=false&v=false", (204,), decode=False)
            self._request("GET", f"/containers/{container_id}/json", (404,), decode=False)
        except DockerError:
            raise DockerError("Docker removal not confirmed; inspect before retrying") from None
        return {"id": container_id, "removed": True}

    def pause(self, container):
        return self._change_paused(container, True)

    def unpause(self, container):
        return self._change_paused(container, False)

    def _change_paused(self, container, paused):
        before = self.inspect(container)
        expected = "paused" if paused else "running"
        if not before["running"] or before["state"] not in ("running", "paused"):
            raise DockerError("Pause and unpause require an active Docker container")
        if before["state"] == expected:
            return before
        cid = before["id"]
        verb = "pause" if paused else "unpause"
        self._request("POST", f"/containers/{cid}/{verb}", (204,), decode=False)
        after = self.inspect(cid)
        if not after["running"] or after["state"] != expected:
            raise DockerError("Docker pause state not confirmed")
        return after

    def rename(self, container_id, expected_name, new_name):
        if not isinstance(container_id, str) or not FULL_ID.fullmatch(container_id):
            raise DockerError("Use the full Docker container ID")
        for name in (expected_name, new_name):
            if not isinstance(name, str) or not CONTAINER.fullmatch(name):
                raise DockerError("Invalid Docker container name")

        before = self.inspect(container_id)
        if before["id"] != container_id or before["names"] != [expected_name]:
            raise DockerError("Docker container name changed; inspect it again")
        if new_name == expected_name:
            return {"id": container_id, "previous_name": expected_name,
                    "name": new_name, "changed": False}

        # CONTAINER restricts the name to unreserved URI characters. Docker
        # itself atomically reserves the destination name or returns conflict.
        self._request("POST", f"/containers/{container_id}/rename?name={new_name}", (204,), decode=False)
        after = self.inspect(container_id)
        if after["id"] != container_id or after["names"] != [new_name]:
            raise DockerError("Docker container rename not confirmed; inspect before retrying")
        return {"id": container_id, "previous_name": expected_name, "name": new_name, "changed": True}

    def configured_resources(self, container):
        view, raw = self._inspect(container)
        config = raw.get("HostConfig")
        if not isinstance(config, dict):
            raise DockerError("Docker resource configuration unavailable")
        fields = (
            ("Memory", "memory_bytes", 0), ("MemorySwap", "memory_swap_bytes", -1),
            ("MemoryReservation", "memory_reservation_bytes", 0), ("NanoCpus", "nano_cpus", 0),
            ("CpuQuota", "cpu_quota_us", -1), ("CpuPeriod", "cpu_period_us", 0),
            ("CpuShares", "cpu_shares", 0),
        )
        result = {"id": view["id"]}
        for field, projected, minimum in fields:
            value = config.get(field)
            result[projected] = value if type(value) is int and minimum <= value <= 2**63 - 1 else None
        return result

    def update_resources(self, container_id, *, memory_bytes=None, nano_cpus=None, memory_swap_bytes=None):
        if not isinstance(container_id, str) or not FULL_ID.fullmatch(container_id):
            raise DockerError("Use the full Docker container ID")
        updates = {}
        for key, value, minimum in (("Memory", memory_bytes, 6 * 1024**2), ("NanoCpus", nano_cpus, 1_000_000)):
            if value is None:
                continue
            if type(value) is not int or not minimum <= value <= 2**63 - 1:
                raise DockerError("Invalid Docker resource limit")
            updates[key] = value
        if memory_swap_bytes is not None:
            if (memory_bytes is None or type(memory_swap_bytes) is not int
                    or (memory_swap_bytes != -1 and not memory_bytes <= memory_swap_bytes <= 2**63 - 1)):
                raise DockerError("Supply memory with an explicit combined memory-and-swap limit or -1")
            updates["MemorySwap"] = memory_swap_bytes
        if not updates:
            raise DockerError("Supply at least one Docker resource limit")

        fields = ("Memory", "MemorySwap", "MemoryReservation", "NanoCpus", "CpuQuota", "CpuPeriod", "CpuShares")

        def read_limits():
            view, raw = self._inspect(container_id)
            config = raw.get("HostConfig")
            if view["id"] != container_id or not isinstance(config, dict):
                raise DockerError("Docker resource configuration unavailable")
            if any(type(config.get(field)) is not int for field in fields):
                raise DockerError("Docker resource configuration incomplete")
            return {field: config[field] for field in fields}

        before = read_limits()
        payload = {key: value for key, value in updates.items() if before[key] != value}
        if "Memory" in payload or "MemorySwap" in payload:
            swap, reservation = updates.get("MemorySwap", before["MemorySwap"]), before["MemoryReservation"]
            if swap == 0:
                raise DockerError("Docker has no explicit swap limit; supply memory_swap_bytes")
            if (swap != -1 and swap < memory_bytes) or reservation > memory_bytes:
                raise DockerError("Memory update conflicts with the swap limit or reservation")
            # Moby treats a zero/omitted swap as unset. Re-send the current
            # explicit total, including -1, so a valid limit is not compared
            # against the stored sentinel as though it were a byte count.
            payload.update(Memory=memory_bytes, MemorySwap=swap)
        if "NanoCpus" in payload and (before["CpuQuota"] > 0 or before["CpuPeriod"] > 0):
            raise DockerError("Nano CPU limit conflicts with existing CPU quota or period")
        desired = before | payload
        if payload:
            try:
                self._request("POST", f"/containers/{container_id}/update", (200,), payload=payload)
            except DockerError:
                # The daemon updates stored config and the live task separately.
                # A readback of stored values cannot turn a failed POST into success.
                try:
                    observed = read_limits()
                except DockerError:
                    observed = None
                if observed == desired:
                    state = "requested configuration observed"
                elif observed == before:
                    state = "previous configuration observed"
                elif observed is None:
                    state = "configuration readback unavailable"
                else:
                    state = "different configuration observed"
                raise DockerError(f"Docker resource update not confirmed: {state}; inspect before retrying") from None
            if read_limits() != desired:
                raise DockerError("Docker resource update not confirmed; inspect before retrying")
        return {"id": container_id, "memory_bytes": desired["Memory"],
                "memory_swap_bytes": desired["MemorySwap"], "nano_cpus": desired["NanoCpus"],
                "changed": bool(payload)}

    def start(self, container):
        return self._change_running(container, "start", True)

    def stop(self, container):
        return self._change_running(container, "stop", False)

    def restart(self, container):
        before, original = self._inspect(container)
        cid = before["id"]
        prior_start = original["State"].get("StartedAt")
        self._request("POST", f"/containers/{cid}/restart", (204,), decode=False)
        after, current = self._inspect(cid)
        started = current["State"].get("StartedAt")
        if (after["id"] != cid or not after["running"] or not isinstance(started, str)
                or not started or started == prior_start):
            raise DockerError("Docker restart not confirmed; inspect container before retrying")
        return after

    def _change_running(self, container, verb, running):
        cid = self.inspect(container)["id"]
        self._request("POST", f"/containers/{cid}/{verb}", (204, 304), decode=False)
        after = self.inspect(cid)
        if after["running"] != running:
            raise DockerError("Docker did not confirm the requested running state")
        return after

def _fields(rows, names):
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise DockerError("Invalid Docker inventory")
    return [{field: row[field] for field in names if isinstance(row.get(field), str)} for row in rows]


def valid_exec_argv(argv):
    return (isinstance(argv, list) and bool(argv)
            and all(isinstance(part, str) and "\0" not in part for part in argv)
            and bool(argv[0]))


def _exec_streams(raw):
    if not isinstance(raw, bytes):
        raise DockerError("Invalid Docker exec stream")
    out, err = bytearray(), bytearray()
    position = 0
    while position < len(raw):
        header = raw[position:position + 8]
        if len(header) != 8 or header[0] not in (1, 2) or header[1:4] != b"\0\0\0":
            raise DockerError("Invalid Docker exec stream frame")
        start = position + 8
        end = start + int.from_bytes(header[4:8], "big")
        if end > len(raw):
            raise DockerError("Incomplete Docker exec stream frame")
        (out if header[0] == 1 else err).extend(raw[start:end])
        position = end
    return out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


def _demultiplex(raw):
    position = 0
    pieces = []
    while position < len(raw):
        header = raw[position:position + 8]
        if len(header) != 8 or header[0] not in (0, 1, 2) or header[1:4] != b"\0\0\0":
            raise DockerError("Invalid Docker log stream frame")
        start = position + 8
        end = start + int.from_bytes(header[4:8], "big")
        if end > len(raw):
            raise DockerError("Incomplete Docker log stream frame")
        pieces.append(raw[start:end])
        position = end
    return b"".join(pieces)


def _strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
