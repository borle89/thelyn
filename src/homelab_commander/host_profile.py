"""Authenticated, bounded host-profile records; no generic host data ingestion."""
import ipaddress
import json
import re
import time
from datetime import datetime, timezone


PROFILE_REFRESH_INTERVAL = 24 * 60 * 60


def _text(value, nullable=False):
    return ((value is None and nullable) or isinstance(value, str) and
            0 < len(value.encode("utf-8")) <= 160 and
            all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _number(value, nullable=False):
    return ((value is None and nullable) or type(value) is int and
            0 <= value <= 2**63 - 1)


def _group(value, keys, source, statuses=("observed", "partial", "unknown")):
    return (isinstance(value, dict) and set(value) == set(keys) | {"status", "source"}
            and value["source"] == source and value["status"] in statuses)


def _addresses(values):
    if not isinstance(values, list) or len(values) > 8:
        return False
    for value in values:
        if not _text(value):
            return False
        try:
            ipaddress.ip_interface(value)
        except ValueError:
            return False
    return True


def valid_profile(value):
    """Reject arbitrary keys and unbounded data; a profile is not a log sink."""
    try:
        if not isinstance(value, dict) or set(value) != {
            "schema_version", "agent_version", "platform", "os", "cpu", "memory",
            "disks", "network", "package_managers", "runtimes"
        }:
            return False
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            return False
        if not _text(value["agent_version"]) or (value["agent_version"] != "dev" and not re.fullmatch(
                r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", value["agent_version"])):
            return False
        if value["platform"] not in ("linux/amd64", "linux/arm64"):
            return False
        os_info, cpu, memory = (value[k] for k in ("os", "cpu", "memory"))
        if not (_group(os_info, ("distribution", "version", "name"), "os-release")
                and all(_text(os_info[k], True) for k in ("distribution", "version", "name"))
                and _group(cpu, ("logical_cpus", "model"), "runtime-and-proc-cpuinfo")
                and _number(cpu["logical_cpus"]) and cpu["logical_cpus"] > 0
                and _text(cpu["model"], True)
                and _group(memory, ("total_bytes",), "proc-meminfo")
                and _number(memory["total_bytes"], True)):
            return False
        disks, network = value["disks"], value["network"]
        if not (_group(disks, ("items", "root_total_bytes"), "sysfs-block-and-statfs")
                and _number(disks["root_total_bytes"], True)
                and isinstance(disks["items"], list) and len(disks["items"]) <= 32):
            return False
        for item in disks["items"]:
            if not (isinstance(item, dict) and set(item) == {"name", "size_bytes", "rotational"}
                    and _text(item["name"]) and _number(item["size_bytes"], True)
                    and (item["rotational"] is None or type(item["rotational"]) is bool)):
                return False
        if not (_group(network, ("interfaces",), "net-interfaces")
                and isinstance(network["interfaces"], list) and len(network["interfaces"]) <= 32):
            return False
        for item in network["interfaces"]:
            if not (isinstance(item, dict) and set(item) == {
                    "name", "up", "mtu", "addresses", "addresses_complete"}
                    and _text(item["name"]) and type(item["up"]) is bool
                    and _number(item["mtu"]) and type(item["addresses_complete"]) is bool
                    and _addresses(item["addresses"])):
                return False
        for key, allowed in (("package_managers", ("apt-get", "dnf", "apk")),
                             ("runtimes", ("docker", "podman", "pveversion"))):
            group = value[key]
            if not (_group(group, ("detected",), "standard-linux-executable-paths",
                           ("observed", "not_detected"))
                    and isinstance(group["detected"], list)
                    and len(group["detected"]) <= len(allowed)
                    and all(item in allowed for item in group["detected"])
                    and len(set(group["detected"])) == len(group["detected"])
                    and bool(group["detected"]) == (group["status"] == "observed")):
                return False
        return len(json.dumps(value).encode("utf-8")) <= 32_768
    except (TypeError, ValueError, UnicodeError):
        return False


class HostProfiles:
    """Store the most recently accepted profile per enrolled agent."""
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS agent_host_profile ("
                "agent_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, profile_json TEXT NOT NULL)"
            )

    def accept(self, agent_id, profile):
        if not valid_profile(profile):
            return False
        if self.db.execute("SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)).fetchone() is None:
            return False
        stamp = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        with self.db:
            self.db.execute(
                "INSERT INTO agent_host_profile VALUES (?,?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET observed_at=excluded.observed_at, profile_json=excluded.profile_json",
                (agent_id, stamp, json.dumps(profile, separators=(",", ":"), sort_keys=True)),
            )
        return True

    def snapshot(self, agent_id, *, current=False):
        row = self.db.execute(
            "SELECT observed_at,profile_json FROM agent_host_profile WHERE agent_id=?", (agent_id,)
        ).fetchone()
        if row is None:
            return {"profile": None, "profile_observed_at": None, "profile_status": "unknown"}
        try:
            now = datetime.fromtimestamp(self.clock(), timezone.utc)
            age = (now - datetime.fromisoformat(row[0])).total_seconds()
            fresh = 0 <= age < PROFILE_REFRESH_INTERVAL
        except (ValueError, TypeError, OSError):
            fresh = False
        return {"profile": json.loads(row[1]), "profile_observed_at": row[0],
                "profile_status": "observed" if current and fresh else "stale"}
