"""Installation OS evidence collected outside the Thelyn container."""
from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import re
import tempfile


INSTALL_HOST_PROFILE_ENV = "HOMELAB_COMMANDER_INSTALL_HOST_PROFILE"
MAX_BYTES = 4096
MAX_LOCAL_ADDRESSES = 32
_LOCAL_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7',
))
MAX_AGE = 24 * 60 * 60
_TEXT_KEYS = ("hostname", "operating_system", "platform")
_NUMBER_KEYS = ("logical_cpus", "memory_bytes", "root_total_bytes")
_EXECUTABLES = {
    "package_managers": ("apt-get", "dnf", "apk"),
    "runtimes": ("docker", "podman", "pveversion"),
}


def _local_literal(value):
    """Only private LAN address literals without a scope zone."""
    if not isinstance(value, str) or "%" in value:
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if not any(addr in network for network in _LOCAL_NETWORKS):
        return None
    return str(addr)


def _runtime_interface(name):
    # Do not advertise Docker/CNI endpoints as LAN entry points. Native Linux
    # bridges (including Proxmox vmbr) remain valid installation OS interfaces.
    return (name.startswith(("docker", "veth", "cni", "flannel", "cali", "podman", "virbr"))
            or re.fullmatch(r"br-[0-9a-f]{12}", name) is not None)


def _address_candidates(interfaces, preferred_interfaces=()):
    candidates = []
    for interface in interfaces:
        if not isinstance(interface, dict):
            continue
        name = interface.get("ifname")
        flags = interface.get("flags")
        if (not isinstance(name, str) or _runtime_interface(name)
                or not isinstance(flags, list) or "UP" not in flags or "LOOPBACK" in flags):
            continue
        for item in interface.get("addr_info", []):
            if (not isinstance(item, dict) or item.get("scope") != "global"
                    or item.get("tentative") or item.get("dadfailed") or item.get("deprecated")
                    or item.get("preferred_life_time") == 0):
                continue
            value = _local_literal(item.get("local"))
            if value is not None:
                addr = ipaddress.ip_address(value)
                candidates.append((addr.version, name not in preferred_interfaces, int(addr), value))
    return list(dict.fromkeys(value for _, _, _, value in sorted(candidates)))[:MAX_LOCAL_ADDRESSES]


def _collect_local_addresses():
    """Best-effort kernel interface inventory; never DNS or container discovery."""
    try:
        result = subprocess.run(["ip", "-j", "address", "show", "up"],
                                check=True, capture_output=True, timeout=5)
        interfaces = json.loads(result.stdout)
        preferred = set()
        for version in ('-4', '-6'):
            try:
                routes = json.loads(subprocess.run(
                    ["ip", "-j", version, "route", "show", "default"],
                    check=True, capture_output=True, timeout=2).stdout)
                preferred.update(route['dev'] for route in routes
                                 if isinstance(route, dict) and isinstance(route.get('dev'), str))
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                pass
        return _address_candidates(interfaces, preferred) if isinstance(interfaces, list) else []
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        return []


def collect():
    """Run on the actual installation OS, not the packaged Core container."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        raise ValueError("Collect installation-host evidence on the installation OS, not inside Docker")
    try:
        os_name = platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        os_name = platform.system()
    try:
        ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        ram = ram if ram > 0 else None
    except (OSError, ValueError):
        ram = None
    try:
        root_total = shutil.disk_usage("/").total
    except OSError:
        root_total = None
    return {
        "schema_version": 1, "scope": "installation-os",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "hostname": socket.gethostname()[:128], "operating_system": (os_name or "Linux")[:128],
        "platform": platform.machine()[:128], "logical_cpus": os.cpu_count(),
        "memory_bytes": ram, "root_total_bytes": root_total,
        "local_addresses": _collect_local_addresses(),
        **{key: [name for name in values if shutil.which(name)] for key, values in _EXECUTABLES.items()},
    }


def _valid(value):
    expected = {"schema_version", "scope", "observed_at"} | set(_TEXT_KEYS) | set(_NUMBER_KEYS) | set(_EXECUTABLES)
    if (not isinstance(value, dict) or set(value) not in (expected, expected | {"local_addresses"})
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["scope"] != "installation-os"):
        return False
    if not all(isinstance(value[k], str) and 0 < len(value[k].encode("utf-8")) <= 512
               and all(ch.isprintable() for ch in value[k]) for k in _TEXT_KEYS):
        return False
    if not all(value[k] is None or (type(value[k]) is int and 0 < value[k] < 2**63) for k in _NUMBER_KEYS):
        return False
    if not all(isinstance(value[k], list) and len(value[k]) <= len(names)
               and all(isinstance(item, str) and item in names for item in value[k])
               and len(set(value[k])) == len(value[k]) for k, names in _EXECUTABLES.items()):
        return False
    addresses = value.get("local_addresses", [])
    if (not isinstance(addresses, list) or len(addresses) > MAX_LOCAL_ADDRESSES
            or any(not isinstance(item, str) or _local_literal(item) != item for item in addresses)
            or len(set(addresses)) != len(addresses)):
        return False
    try:
        stamp = datetime.fromisoformat(value["observed_at"])
        return stamp.tzinfo is not None
    except (TypeError, ValueError):
        return False


def write(path: Path):
    evidence = collect()
    if not _valid(evidence):
        raise ValueError("invalid installation-host evidence")
    raw = json.dumps(evidence).encode("utf-8") + b"\n"
    if len(raw) > MAX_BYTES:
        raise ValueError("installation-host evidence too large")
    # Use the caller's existing configuration directory; no new host mount or service.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(raw)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def read(path, *, clock=lambda: datetime.now(timezone.utc)):
    if not path or not Path(path).is_absolute():
        return None
    try:
        with Path(path).open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        value = json.loads(raw)
        if not _valid(value):
            return None
        age = (clock() - datetime.fromisoformat(value["observed_at"])).total_seconds()
        return value, "observed" if 0 <= age < MAX_AGE else "stale"
    except (OSError, UnicodeError, TypeError, ValueError):
        return None


def local_host_addresses(path=None, *, clock=lambda: datetime.now(timezone.utc)):
    """Fresh, operator-supplied installation OS evidence for first setup only.

    Older host profiles remain readable but provide no address candidates.
    Never substitute the application container, proxy address or hostname.
    """
    observed = read(os.environ.get(INSTALL_HOST_PROFILE_ENV) if path is None else path, clock=clock)
    if observed is None or observed[1] != "observed":
        return []
    return list(observed[0].get("local_addresses", []))


def main():
    import argparse
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("path", type=Path, help="existing installation configuration directory file")
    args = command.parse_args()
    write(args.path)


if __name__ == "__main__":
    main()
