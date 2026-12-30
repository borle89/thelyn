#!/usr/bin/env python3
"""Install a fresh Thelyn CE Compose deployment from trusted release source or known images."""
from __future__ import annotations

import argparse
import json
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]
UID = GID = 10001
BASE_FILES = (
    "compose.mcp.yaml", "https/compose.yaml", "web-ui/compose.yaml",
    "web-ui/compose.bootstrap.yaml", "compose.api-targets.yaml",
    "compose.history.yaml", "compose.standard-ce.yaml",
    "web-ui/compose.uninstall.yaml",
)
CONFIG_FILES = ("stack", ".env", "web.env", "config", "api-targets",
                "http-credential", "uninstall-ownership.json")
SERVICES = {"mcp", "web-ui", "api-target-profiles", "history", "webhook-out"}


def run(args, *, cwd=None, env=None, capture=False, check=True):
    return subprocess.run(list(map(str, args)), cwd=cwd, env=env, check=check,
                          text=True, stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def clean_environment():
    # An existing deployment's shell variables must not override this fresh
    # installation's .env. Keep normal Docker transport/configuration intact.
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("COMMANDER_", "HOMELAB_COMMANDER_", "COMPOSE_"))}


def port(value):
    value = int(value)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("Port must be between 1 and 65535")
    return value


# Restrict the direct HTTP listener to a single LAN or loopback IPv4 address.
LAN_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def bind_address(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as error:
        raise ValueError("Address must be a LAN or loopback IPv4 address") from error
    if not (address.is_loopback or any(address in network for network in LAN_NETWORKS)):
        raise ValueError("Address must be a LAN or loopback IPv4 address")
    return str(address)


def detect_address():
    """Select an unambiguous private address on an interface with a default route."""
    try:
        routes = json.loads(run(["ip", "-j", "-4", "route", "show", "default"], capture=True).stdout)
        addresses = json.loads(run(["ip", "-j", "-4", "address", "show", "up"], capture=True).stdout)
        devices = {route.get("dev") for route in routes}
        candidates = set()
        for interface in addresses:
            if interface.get("ifname") not in devices:
                continue
            for info in interface.get("addr_info", []):
                address = ipaddress.IPv4Address(info["local"])
                if info.get("scope") == "global" and any(address in network for network in LAN_NETWORKS):
                    candidates.add(str(address))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        raise ValueError("Cannot detect a LAN address; specify --address explicitly") from error
    if len(candidates) != 1:
        raise ValueError("Cannot select one LAN address; specify --address explicitly (127.0.0.1 for loopback)")
    return candidates.pop()


def new_path(path):
    path = Path(path).absolute()
    if path.resolve() != path or len(path.parts) < 3 or path.exists() or path.is_symlink():
        raise ValueError(f"Choose a new canonical installation directory: {path}")
    if not path.parent.is_dir():
        raise ValueError(f"Installation parent does not exist: {path.parent}")
    return path


def env_line(name, value):
    # Compose dotenv single-quoted values are literal, not interpolated.
    value = str(value)
    if "\n" in value or "\r" in value:
        raise ValueError("Deployment values must be single-line")
    return name + "='" + value.replace("'", "\\'") + "'\n"


def private_file(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    os.chown(path, UID, GID)


def prepare(root, state, project, core_image, http_image, web_port, mcp_port,
            docker_socket=None, *, address="127.0.0.1", web_mode="http", source=SOURCE):
    """Populate only a new deployment directory, retaining the existing overlay contracts."""
    if web_mode not in ("http", "https"):
        raise ValueError("Web access mode must be http or https")
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    for name in ("config", "web-state", "api-targets"):
        directory = root / name
        directory.mkdir(mode=0o700)
        os.chown(directory, UID, GID)
    private_file(root / "config/credentials.json", '{"credentials": {}}\n')
    private_file(root / "http-credential", secrets.token_urlsafe(32) + "\n")
    files = list(BASE_FILES)
    if docker_socket is not None:
        files.append("compose.local-docker.yaml")
    for filename in files:
        dest = root / "stack" / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "packaging" / filename, dest)
    # Standard CE uses one shared durable audit log. Enabling the volatile
    # stderr sink as well breaks Web SSH/Tune's exact-one-sink contract.
    (root / "web.env").write_text("HOMELAB_COMMANDER_PROXMOX_CONFIG=\n", encoding="utf-8")
    values = {
        "COMPOSE_PROJECT_NAME": project,
        "COMPOSE_FILE": ":".join("stack/" + name for name in files),
        "COMMANDER_MCP_IMAGE": core_image,
        "COMMANDER_HTTP_IMAGE": http_image,
        "COMMANDER_CONFIG_DIR": root / "config",
        "COMMANDER_PROXMOX_CONFIG": "",
        "COMMANDER_WEB_UI_CONFIG_DIR": root / "config",
        "COMMANDER_WEB_UI_ENV_FILE": root / "web.env",
        "COMMANDER_WEB_UI_STATE_DIR": root / "web-state",
        "COMMANDER_WEB_UI_TARGET_PROFILES_DIR": root / "api-targets",
        "COMMANDER_WEB_ACCESS_MODE": web_mode,
        "COMMANDER_WEB_UI_PUBLISH_PORT": web_port,
        "COMMANDER_WEB_UI_PUBLISH_IP": address,
        "COMMANDER_HTTP_PUBLISH_IP": address,
        "COMMANDER_HTTP_PUBLISH_PORT": mcp_port,
        "COMMANDER_HTTP_AUTHORITY": f"{address}:{mcp_port}",
        "COMMANDER_MCP_LOCAL_URL": f"http://{address}:{mcp_port}/mcp",
        "COMMANDER_HTTP_CREDENTIAL_FILE": root / "http-credential",
        "COMMANDER_UNINSTALL_STATE_DIR": state,
        "COMMANDER_HISTORY_DB": "/var/lib/commander/history/history.sqlite",
        "COMMANDER_HISTORY_AUDIT_FILE": "/var/lib/commander/history/audit.jsonl",
    }
    if docker_socket is not None:
        values["COMMANDER_LOCAL_DOCKER_SOCKET"] = docker_socket
        values["COMMANDER_LOCAL_DOCKER_GID"] = docker_socket.stat().st_gid
    dotenv = root / ".env"
    dotenv.write_text("# Deployment paths and image references; no credential values.\n"
                      + "".join(env_line(k, v) for k, v in values.items()), encoding="utf-8")
    dotenv.chmod(0o600)


def compose(root, *args, capture=False, check=True):
    return run(["docker", "compose", "--env-file", root / ".env",
                *args], cwd=root, env=clean_environment(), capture=capture, check=check)


def ownership(root, config, project):
    """Use Compose's actual resource names; never claim an existing unrelated deployment."""
    if config.get("name") != project or set(config.get("services", {})) != SERVICES:
        raise ValueError("Unexpected standard CE Compose project or services")
    volumes = config.get("volumes", {})
    if set(volumes) != {"commander-state", "history-state"} or set(config.get("networks", {})) != {"default"}:
        raise ValueError("Unexpected standard CE storage or network")
    if any(v.get("external") for v in volumes.values()) or config["networks"]["default"].get("external"):
        raise ValueError("Standard fresh installation must own its resources")
    value = {
        "project": project,
        "services": {"external": [], "turnback": [], "main": sorted(SERVICES)},
        "gateway_service": None,
        "roots": [str(root)],
        "files": [{"root": str(root), "path": str(root / file), "kind": "configuration"}
                  for file in CONFIG_FILES]
                 + [{"root": str(root), "path": str(root / "web-state"), "kind": "data"}],
        "volumes": [{"name": volumes[name]["name"], "kind": kind}
                    for name, kind in (("commander-state", "data"), ("history-state", "history"))],
        "networks": [config["networks"]["default"]["name"]],
    }
    target = root / "uninstall-ownership.json"
    target.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)
    return target


def check_new_project(project, config):
    # Labels detect an existing deployment even if it is stopped. Also reject
    # name collisions with unlabeled resources; do not adopt any existing data.
    label = "label=com.docker.compose.project=" + project
    for cmd in (["ps", "-aq", "--filter", label], ["volume", "ls", "-q", "--filter", label],
                ["network", "ls", "-q", "--filter", label]):
        if run(["docker", *cmd], capture=True).stdout.strip():
            raise ValueError("The chosen Compose project already owns resources")
    for kind in ("volumes", "networks"):
        existing = set(run(["docker", kind[:-1], "ls", "--format", "{{.Name}}"],
                           capture=True).stdout.splitlines())
        if any(row["name"] in existing for row in config[kind].values()):
            raise ValueError("A standard Compose resource name already exists")


def build_images(core, http, source=SOURCE):
    run(["docker", "build", "--tag", core, "--file", source / "packaging/mcp/Dockerfile", source])
    run(["docker", "build", "--tag", http, "--build-arg", f"COMMANDER_BASE_IMAGE={core}",
         "--file", source / "packaging/https/Dockerfile", source / "packaging/https"])


def capture_inventory(root, source=SOURCE):
    path = root / "config/installation-host.json"
    result = run([sys.executable, source / "src/homelab_commander/installation_inventory.py", path],
                 capture=True, check=False)
    if result.returncode == 0 and path.is_file():
        path.chmod(0o600)
        os.chown(path, UID, GID)
    else:
        print("Installation-host observation unavailable; capture can be retried after setup.", file=sys.stderr)


def provision(root, state, manifest, *, automatic=True, source=SOURCE):
    argv = [sys.executable, source / "src/homelab_commander/full_uninstall.py", "setup",
            "--state", state, "--manifest", manifest]
    if automatic:
        argv.append("--systemd")
    run(argv)


def start_services(root):
    # Both state volumes are created by Compose and shared by the existing
    # UID. The nested History volume must also be initialized before agents
    # or Web/History can write it. Never reset an existing operator database.
    compose(root, "run", "--rm", "--no-deps", "-T", "--user", "0:0", "--entrypoint", "python",
            "web-ui", "-c",
            "import os; p='/var/lib/commander/history'; os.chown(p,10001,10001); os.chmod(p,0o700)")
    compose(root, "up", "-d", "--no-build", "--pull", "never")


def bootstrap(root):
    compose(root, "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "web-ui", "-c",
            "import os; from homelab_commander.web_bootstrap import WebBootstrap; "
            "print(WebBootstrap(os.environ['HOMELAB_COMMANDER_WEB_BOOTSTRAP_DIR']).initialize() "
            "or 'First-time setup was already initialized.')")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe_mcp(opener, mcp_port, token, *, address="127.0.0.1"):
    """Exercise the actual authenticated HTTP MCP transport, not only its listener."""
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}

    def rpc(method, params=None, *, ident=None):
        data = {"jsonrpc": "2.0", "method": method}
        if ident is not None:
            data["id"] = ident
        if params is not None:
            data["params"] = params
        request = urllib.request.Request(f"http://{address}:{mcp_port}/mcp", headers=headers,
                                         data=json.dumps(data).encode())
        with opener.open(request, timeout=3) as response:
            if response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            if ident is None and response.status in (200, 202, 204):
                return None
            if response.status != 200:
                raise ValueError("MCP request rejected")
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                result = None
                for _ in range(32):
                    line = response.readline(1024 * 1024)
                    if not line:
                        break
                    if line.startswith(b"data: "):
                        frame = json.loads(line[6:])
                        if isinstance(frame, dict) and frame.get("id") == ident:
                            result = frame
                            break
            else:
                result = json.loads(response.read(1024 * 1024))
        if not isinstance(result, dict) or result.get("id") != ident or "result" not in result:
            raise ValueError("MCP response rejected")
        return result["result"]

    initial = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "thelyn-install-check", "version": "1"}}, ident=1)
    if not isinstance(initial, dict) or not initial.get("protocolVersion"):
        raise ValueError("MCP initialization missing protocol")
    headers["MCP-Protocol-Version"] = initial["protocolVersion"]
    rpc("notifications/initialized")
    tools = rpc("tools/list", ident=2)
    if {t["name"] for t in tools.get("tools", [])} != {
            "operation_discover", "operation_query", "operation_execute", "operation_job",
            "operation_transfer", "operation_configure"}:
        raise ValueError("MCP tool catalogue unavailable")
    result = rpc("tools/call", {"name": "operation_query",
                               "arguments": {"operation": "core.commander_info", "parameters": {}}},
                 ident=3)
    if result.get("isError") or not result.get("content"):
        raise ValueError("MCP core query failed")


def verify_services(root, web_port, mcp_port, *, address="127.0.0.1", web_mode="http", timeout=60):
    # The generated credential stays in its local protected file and memory.
    # Neither a proxy nor an HTTP redirect may receive it.
    token = (root / "http-credential").read_text(encoding="ascii").strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://{address}:{web_port}/health", timeout=3) as response:
                if response.status != 200:
                    raise ValueError("Web unavailable")
            probe_mcp(opener, mcp_port, token, address=address)
            # Verify actual Web-to-Core socket as well as both listening services.
            proof = compose(root, "exec", "-T", "web-ui", "python", "-c",
                            "import os; from homelab_commander.web_core_reads import actions; "
                            f"assert os.environ.get('HOMELAB_COMMANDER_WEB_ACCESS_MODE') == {web_mode!r}; "
                            "assert isinstance(actions(os.environ)[0]()['operations'], list)",
                            capture=True, check=False)
            if proof.returncode == 0:
                return
        except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
            pass
        time.sleep(1)
    raise RuntimeError("Thelyn did not become ready; inspect docker compose ps and logs")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New installation directory")
    parser.add_argument("--project", default="thelyn", help="Unique Docker Compose project name")
    parser.add_argument("--address", help="LAN IPv4 address to bind both services (or 127.0.0.1 for loopback)")
    parser.add_argument("--web-port", type=port, default=18544)
    parser.add_argument("--web-mode", choices=("http", "https"), default="http",
                        help="Browser access mode (default: http; https requires a TLS reverse proxy)")
    parser.add_argument("--mcp-port", type=port, default=18543)
    parser.add_argument("--local-docker", action="store_true", help="Connect this Docker Engine as the first target")
    parser.add_argument("--docker-socket", type=Path, default=Path("/var/run/docker.sock"))
    parser.add_argument("--core-image", help="Previously verified local Core image reference")
    parser.add_argument("--http-image", help="Matching previously verified local HTTP image reference")
    parser.add_argument("--manual-uninstall-worker", action="store_true",
                        help="Register owner state without a systemd path worker (manual owner workflow)")
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise ValueError("Run as the deployment owner (root) on the installation host")
        root = new_path(args.directory)
        state = new_path(root.with_name(root.name + "-uninstall"))
        if any(c.isspace() or c in "%$" for c in str(state)):
            raise ValueError("The independent uninstall worker needs a systemd-compatible state path")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
            raise ValueError("Invalid Compose project name")
        if args.web_port == args.mcp_port:
            raise ValueError("Web and MCP ports must differ")
        if bool(args.core_image) != bool(args.http_image):
            raise ValueError("Supply both matching local image references, or neither to build from source")
        socket = args.docker_socket.absolute() if args.local_docker else None
        if socket is not None and not stat.S_ISSOCK(socket.stat().st_mode):
            raise ValueError("The selected Docker socket is not an existing Unix socket")
        address = bind_address(args.address) if args.address else detect_address()
        run(["docker", "info"], capture=True)
        run(["docker", "compose", "version"], capture=True)
        version = tomllib.loads((SOURCE / "pyproject.toml").read_text())["project"]["version"]
        tag = version + "-" + secrets.token_hex(5)
        core = args.core_image or f"thelyn-local/core:{tag}"
        http = args.http_image or f"thelyn-local/http:{tag}"
        prepare(root, state, args.project, core, http, args.web_port, args.mcp_port, socket, address=address, web_mode=args.web_mode)
        config = json.loads(compose(root, "config", "--format", "json", capture=True).stdout)
        if config.get("services", {}).get("web-ui", {}).get("environment", {}).get("HOMELAB_COMMANDER_WEB_ACCESS_MODE") != args.web_mode:
            raise ValueError("Compose Web access mode does not match the selected mode")
        check_new_project(args.project, config)
        manifest = ownership(root, config, args.project)
        if args.core_image is None:
            build_images(core, http)
        else:
            for image in (core, http):
                run(["docker", "image", "inspect", image], capture=True)
        capture_inventory(root)
        # The source-tree path is also needed for in-process installer callers.
        if str(SOURCE/"scripts") not in sys.path:
            sys.path.insert(0,str(SOURCE/"scripts"))
        from self_update_ce import public_images, provision as provision_update
        if public_images(core,http):
            provision_update(root,automatic=True)
            # Update worker is part of the installed configuration, tracked by
            # the same owner manifest for standard uninstall.
            value=json.loads(manifest.read_text())
            value["files"].append({"root":str(root),"path":str(root/"update-worker"),"kind":"configuration"})
            manifest.write_text(json.dumps(value,indent=2)+"\n")
        provision(root, state, manifest, automatic=not args.manual_uninstall_worker)
        start_services(root)
        verify_services(root, args.web_port, args.mcp_port, address=address, web_mode=args.web_mode)
        bootstrap(root)
        print(f"Web access mode: {args.web_mode}")
        if args.web_mode == "http":
            print(f"Web setup: http://{address}:{args.web_port}/setup")
            print("Warning: HTTP sends passwords and session data in cleartext; use a trusted network or SSH tunnel.")
        else:
            print(f"Web backend: http://{address}:{args.web_port} (configure your HTTPS reverse proxy)")
            print("Open /setup through the trusted HTTPS proxy; see docs/QUICKSTART.md.")
        print(f"MCP: http://{address}:{args.mcp_port}/mcp. Deployment directory: {root}")
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # Captured subprocess output can contain deployment details. Report
        # only the failure type for command errors and retain state for repair.
        detail = "A deployment command failed." if isinstance(error, subprocess.SubprocessError) else str(error)
        print(f"Thelyn installation incomplete: {detail} Existing deployment files are retained.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
