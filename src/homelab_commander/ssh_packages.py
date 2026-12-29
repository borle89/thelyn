"""Read package candidates from a managed SSH host's local metadata."""
import json
import os
import re
import shlex
import stat
import tempfile
import time
from urllib.parse import urlsplit

from . import tune_candidates

_PATTERNS = {
    "apt": re.compile(r"^([^ /]+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from: (\S+)\]$"),
    "apk": re.compile(r"^(.+)-([0-9][^ ]*)\s+<\s+(\S+)$"),
    "dnf": re.compile(r"^([A-Za-z0-9_+.-]+\.[A-Za-z0-9_]+)\s+(\S+)\s+\S+$"),
}


def manager(os_release):
    fields = {}
    for line in os_release.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key] = value.strip("\"'")
    for identity in (fields.get("ID", "") + " " + fields.get("ID_LIKE", "")).split():
        if identity in ("debian", "ubuntu"):
            return "apt"
        if identity in ("fedora", "rhel", "centos", "rocky", "almalinux"):
            return "dnf"
        if identity == "alpine":
            return "apk"
    return ""


def parse(manager_name, output):
    rows = []
    for line in output.splitlines():
        match = _PATTERNS[manager_name].fullmatch(line.strip())
        if not match:
            continue
        groups = match.groups()
        name, installed, available = ((groups[0], groups[3], groups[2]) if manager_name == "apt"
                                      else (groups[0], groups[1], groups[2]) if manager_name == "apk"
                                      else (groups[0], "", groups[1]))
        rows.append({"name": name, "installed_version": installed, "available_version": available})
    return rows


def _source_category(host):
    if host == "download.docker.com":
        return "docker"
    if host in ("download.proxmox.com", "enterprise.proxmox.com"):
        return "proxmox"
    if host in ("deb.debian.org", "security.debian.org", "archive.debian.org",
                "archive.ubuntu.com", "security.ubuntu.com") or host.endswith(".archive.ubuntu.com"):
        return "linux"
    return "unknown"


def enrich_apt_policy(rows, output):
    by_name = {}
    for i, row in enumerate(rows):
        by_name.setdefault(row["name"], []).append(i)
    current, active, found = [], [], {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not raw[0].isspace() and line.endswith(":"):
            current, active = by_name.get(line[:-1], []), []
            continue
        fields = line.split()
        if len(fields) == 3 and fields[0] == "***":
            fields = fields[1:]
        if len(fields) == 2 and re.fullmatch(r"-?[0-9]+", fields[1]):
            active = [i for i in current if rows[i]["available_version"] == fields[0]]
            continue
        if len(fields) < 3 or not re.fullmatch(r"-?[0-9]+", fields[0]):
            continue
        try:
            url = urlsplit(fields[1])
            host = url.hostname
        except ValueError:
            continue
        if url.scheme not in ("http", "https"):
            if fields[1] == "/var/lib/dpkg/status":
                continue
            host = "unknown"
        for i in active:
            found.setdefault(i, set()).add((host or "unknown").lower())
    for i, hosts in found.items():
        categories = {_source_category(host) for host in hosts}
        rows[i]["category"] = next(iter(categories)) if len(categories) == 1 else "unknown"
        if all(_source_category(host) != "unknown" for host in hosts):
            rows[i]["origin"] = ", ".join(sorted(hosts))


def check(alias, profile, *, full=False, provenance=True):
    from . import host_client

    def run(command):
        # The marker retains the command status while SSH itself reports transport errors.
        script = "LC_ALL=C LANG=C; export LC_ALL LANG; " + command + "; rc=$?; printf '\\n__HC_EXIT_%s\\n' \"$rc\""
        raw = host_client._exchange(host_client._managed_argv(alias, profile, script), b"", decode=False,
                                    max_reply=None)
        output = raw.decode("utf-8")
        match = re.search(r"\n__HC_EXIT_([0-9]+)\n\Z", output)
        if not match:
            raise ValueError("missing command status")
        return output[:match.start()], int(match.group(1))

    report = tune_candidates.empty_report("unavailable")
    try:
        release, code = run("cat /etc/os-release")
        if code:
            return report
        name = manager(release)
        report["manager"] = name
        commands = {"apt": "apt list --upgradable", "dnf": "dnf -q --cacheonly check-update",
                    "apk": "apk --no-network version -l '<'"}
        if not name:
            report["status"] = "unsupported"
            return report
        output, code = run(commands[name])
        if code != 0 and not (name == "dnf" and code == 100):
            return report
        rows = parse(name, output)
        if name == "dnf" and code == 100 and not rows:
            return report
        report["truncated"] = not full and len(rows) > 100
        if not full:
            rows = rows[:100]
        if name == "dnf":
            for row in rows:
                version, rc = run("rpm -q --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}' " + shlex.quote(row["name"]))
                if rc == 0:
                    row["installed_version"] = version.strip()
        if name == "apt" and provenance:
            for offset in range(0, len(rows), 100):
                batch = rows[offset:offset+100]
                names = [shlex.quote(row["name"]) for row in batch
                         if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+.:_-]*", row["name"])]
                if not names:
                    continue
                try:
                    policy, rc = run("apt-cache policy " + " ".join(names))
                    if rc == 0:
                        enrich_apt_policy(batch, policy)
                except (OSError, ValueError, UnicodeError, TimeoutError, host_client.subprocess.TimeoutExpired):
                    # Candidate discovery remains useful when origin evidence is unavailable.
                    continue
        report.update(status="checked_cached", packages=rows)
    except (OSError, ValueError, UnicodeError, TimeoutError, host_client.subprocess.TimeoutExpired):
        pass
    return report


def _cache_path(profile):
    return profile["directory"] / ".package-candidates.json"


def snapshot(profile):
    try:
        fd = os.open(_cache_path(profile), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise ValueError("invalid cache")
            data = json.load(stream)
        if not isinstance(data, dict) or not tune_candidates.valid_report(data["last_report"]):
            raise ValueError
        report = data["report"]
        if report is not None and (not tune_candidates.valid_report(report) or report["status"] != "checked_cached"):
            raise ValueError
        attempt, success = data["last_attempt"], data["last_success"]
        if not isinstance(attempt, (int, float)) or (success is not None and not isinstance(success, (int, float))):
            raise ValueError
        interval = tune_candidates.check_interval()
        fresh = data["last_report"]["status"] == "checked_cached" and success is not None and 0 <= time.time() - success < interval
        return {"status": data["last_report"]["status"], "evidence_state": "fresh" if fresh else "stale" if report else "none",
                "connection": "connected" if fresh else "offline", "last_attempt": attempt, "last_success": success,
                "next_due": attempt + interval, "interval_seconds": interval, "report": report}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"status": "unchecked", "evidence_state": "none", "connection": "offline", "last_attempt": None,
                "last_success": None, "next_due": None, "interval_seconds": tune_candidates.check_interval(), "report": None}


def record(profile, report):
    previous = snapshot(profile)
    now = time.time()
    success = report["status"] == "checked_cached"
    data = {"last_attempt": now, "last_success": now if success else previous["last_success"],
            "last_report": report, "report": report if success else previous["report"]}
    path = _cache_path(profile)
    fd, temporary = tempfile.mkstemp(prefix=".package-candidates-", dir=profile["directory"])
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
