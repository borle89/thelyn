"""Deployment-owner uninstall worker. The UI can request, not run host commands."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tempfile

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\Z")
KINDS = {"external", "configuration", "data", "history", "backup", "turnback"}
OPTIONS = {"turnback", "history", "backup"}
LIMIT = 65536


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Uninstall file too large")
    return json.loads(raw)


def write_json(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".uninstall-", dir=path.parent)
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
        os.chmod(tmp, 0o644)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def named(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError("Invalid resource name")
    return value


def owned_path(value, root):
    root, path = Path(root), Path(value)
    if not path.is_absolute() or path == root or not path.is_relative_to(root):
        raise ValueError("Owned path must be inside the declared installation root")
    if path.resolve(strict=False) != path:
        raise ValueError("Owned path cannot traverse a symlink")
    return path


def manifest(value):
    if not isinstance(value, dict) or set(value) != {"project", "services", "gateway_service", "roots", "files", "volumes", "networks"}:
        raise ValueError("Invalid uninstall ownership manifest")
    project = named(value["project"])
    groups = value["services"]
    if not isinstance(groups, dict) or set(groups) != {"external", "turnback", "main"}:
        raise ValueError("Invalid phase groups")
    services = [named(s) for group in groups.values() for s in group]
    if not groups["main"] or len(set(services)) != len(services):
        raise ValueError("Invalid or duplicate services")
    if value["gateway_service"] is not None and value["gateway_service"] not in groups["main"]:
        raise ValueError("Agent gateway must survive the external phase")
    roots = [Path(p) for p in value["roots"]]
    if any(not p.is_absolute() or p.resolve() != p or len(p.parts) < 3 for p in roots):
        raise ValueError("Declare canonical dedicated installation roots")
    allpaths = []
    for row in value["files"]:
        if set(row) != {"root", "path", "kind"} or row["kind"] not in KINDS or Path(row["root"]) not in roots:
            raise ValueError("Invalid owned file entry")
        path = owned_path(row["path"], row["root"])
        if any(path == p or path.is_relative_to(p) or p.is_relative_to(path) for p in allpaths):
            raise ValueError("Overlapping ownership entries")
        allpaths.append(path)
    names = set()
    for row in value["volumes"]:
        if set(row) != {"name", "kind"} or row["kind"] not in KINDS or named(row["name"]) in names:
            raise ValueError("Invalid owned volume entry")
        names.add(row["name"])
    if len(set(map(named, value["networks"]))) != len(value["networks"]):
        raise ValueError("Duplicate networks")
    return value


def inventory(value):
    # The UI receives only declared ownership and labels, never secrets.
    # Every current container and agent is re-read by the worker before execution.
    return {"project": value["project"], "services": value["services"], "gateway_service": value["gateway_service"],
            "files": value["files"], "volumes": value["volumes"], "networks": value["networks"]}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def request(value, expected):
    if not isinstance(value, dict) or set(value) != {"inventory", "options", "agents"} or value["inventory"] != expected:
        raise ValueError("Installation inventory changed; preview again")
    options = value["options"]
    if not isinstance(options, list) or set(options) - OPTIONS or len(set(options)) != len(options):
        raise ValueError("Invalid uninstall options")
    agents = value["agents"]
    if not isinstance(agents, list) or len(set(map(named, agents))) != len(agents):
        raise ValueError("Invalid confirmed agents")
    return set(options), set(agents)


class Docker:
    def __init__(self, value, run=subprocess.run):
        self.value = value
        self.run = run

    def call(self, *args):
        p = self.run(["docker", *args], check=True, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, text=True, timeout=60)
        return p.stdout.strip()

    def resources(self):
        names = self.call("ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.value["project"]).splitlines()
        result = {}
        for ident in names:
            row, = json.loads(self.call("inspect", ident))
            labels = row.get("Config", {}).get("Labels") or {}
            if labels.get("com.docker.compose.project") != self.value["project"]:
                raise RuntimeError("Project container ownership was not confirmed")
            service = labels.get("com.docker.compose.service")
            if service in result:
                raise RuntimeError("Scaled services require deployment-owner cleanup")
            result[service] = ident
        return result

    def roster(self):
        gateway = self.value["gateway_service"]
        if gateway is None:
            return {}
        return self.agent_call("roster")

    def agent_call(self, action, *args):
        gateway = self.resources().get(self.value["gateway_service"])
        if not gateway:
            raise RuntimeError("Agent gateway not available")
        script = """import json,sys,os
from homelab_commander.host_client import _agent_roster
if sys.argv[1]=='roster':
    if not os.environ.get('HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET'):
        raise RuntimeError('Agent gateway socket not configured')
    value=_agent_roster()
else:
    from homelab_commander.agent_uninstall import uninstall_actions
    actions=uninstall_actions(os.environ)
    if actions is None:
        raise RuntimeError("Agent uninstall unavailable")
    start,status=actions
    value=(start if sys.argv[1]=="start" else status)(*sys.argv[2:])
print(json.dumps(value))
"""
        return json.loads(self.call("exec", gateway, "python3", "-c", script, action, *args))

    def remove_services(self, services):
        for service in services:
            resource = self.resources().get(service)
            if resource:
                self.call("stop", resource)
                self.call("rm", resource)
        if set(services) & self.resources().keys():
            raise RuntimeError("Container removal not confirmed")

    def remove_volume(self, name):
        if name not in self.call("volume", "ls", "-q").splitlines():
            return
        row, = json.loads(self.call("volume", "inspect", name))
        if (row.get("Labels") or {}).get("com.docker.compose.project") != self.value["project"]:
            raise RuntimeError("Volume is not owned by the installation")
        self.call("volume", "rm", name)

    def remove_network(self, name):
        if name not in self.call("network", "ls", "--format", "{{.Name}}").splitlines():
            return
        row, = json.loads(self.call("network", "inspect", name))
        if (row.get("Labels") or {}).get("com.docker.compose.project") != self.value["project"]:
            raise RuntimeError("Network is not owned by the installation")
        if row.get("Containers"):
            return False
        self.call("network", "rm", name)
        return True


def remove_path(row):
    path = owned_path(row["path"], row["root"])
    if not path.exists():
        return
    # is_mount alone misses same-filesystem bind mounts on Linux.
    try:
        mounts = [Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4]))
                  for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    except OSError:
        mounts = []
    if path.is_mount() or any(m == path or m.is_relative_to(path) for m in mounts):
        raise RuntimeError("Mounted path requires deployment-owner cleanup")
    if path.is_dir():
        # No following symlinks or deletion outside this exact declared directory.
        for folder, dirs, _ in os.walk(path, followlinks=False):
            if any((Path(folder) / d).is_mount() for d in dirs):
                raise RuntimeError("Nested mount requires deployment-owner cleanup")
        shutil.rmtree(path)
    else:
        path.unlink()


class Worker:
    def __init__(self, state, value, docker=None, sleeper=time.sleep):
        self.state = Path(state)
        self.value = manifest(value)
        self.docker = docker or Docker(value)
        self.sleep = sleeper
        self.status_path = self.state / "status.json"
        self.plan_path = self.state / "active.json"

    def report(self, plan, status, message):
        write_json(self.plan_path, plan)
        write_json(self.status_path, {"status": status, "phase": plan["phase"], "message": message,
                                      "completed_agents": sorted(plan["agents"]), "agent_jobs": plan["jobs"]})

    def execute(self, options, agents):
        plan = (read_json(self.plan_path) if self.plan_path.exists()
                else {"inventory": fingerprint(inventory(self.value)), "options": sorted(options),
                      "phase": "agents", "agents": [], "jobs": {}, "confirmed": sorted(agents)})
        if (plan["options"] != sorted(options) or plan["confirmed"] != sorted(agents)
                or plan["inventory"] != fingerprint(inventory(self.value))):
            raise ValueError("Retry must use the same confirmed inventory and options")
        try:
            self.report(plan, "running", "Removing installation")
            if plan["phase"] == "agents":
                # All enrolled agents, including offline ones, are represented.
                declared = set(sum(self.value["services"].values(), []))
                if set(self.docker.resources()) - declared:
                    raise RuntimeError("Undeclared project containers; owner inventory is incomplete")
                roster = self.docker.roster()
                if set(roster) - agents:
                    raise RuntimeError("New agents appeared after confirmation; cannot remove unexpected hosts")
                remaining = agents - set(plan["agents"])
                for agent in sorted(remaining):
                    if agent not in plan["jobs"] or roster.get(agent) == "connected":
                        result = self.docker.agent_call("start", agent)
                        if result.get("status") == "completed":
                            plan["agents"].append(agent)
                            self.report(plan, "running", "Agent removal confirmed")
                            continue
                        if result.get("status") != "pending" or not result.get("job_id"):
                            raise RuntimeError("Agent uninstall not accepted: " + agent)
                        plan["jobs"][agent] = result["job_id"]
                        self.report(plan, "running", "Agent removal requested")
                    for _ in range(60):
                        result = self.docker.agent_call("status", agent, plan["jobs"][agent])
                        if result.get("status") == "completed":
                            plan["agents"].append(agent)
                            plan["jobs"].pop(agent, None)
                            self.report(plan, "running", "Agent removal confirmed")
                            break
                        if result.get("reason") == "agent_offline":
                            raise RuntimeError("Agent offline: " + agent + "; use its local uninstall command")
                        if result.get("status") == "failed":
                            plan["jobs"].pop(agent, None)
                            raise RuntimeError("Agent removal failed: " + agent)
                        self.sleep(2)
                    else:
                        raise RuntimeError("Agent removal pending: " + agent)
                if self.docker.roster():
                    raise RuntimeError("Agent registration removal not confirmed")
                plan["phase"] = "external"
                self.report(plan, "running", "Agents removed")
            if plan["phase"] == "external":
                self.docker.remove_services(self.value["services"]["external"] +
                                           (self.value["services"]["turnback"] if "turnback" in options else []))
                for row in self.value["files"]:
                    if row["kind"] == "external" or ("turnback" in options and row["kind"] == "turnback"):
                        remove_path(row)
                plan["phase"] = "main"
                self.report(plan, "running", "External components removed")
            if plan["phase"] == "main":
                # Disable the exact standard update worker before removing the
                # owned installation; never stop an in-flight image switch.
                for row in self.value["files"]:
                    if row["path"] == str(Path(row["root"])/"update-worker"):
                        base="thelyn-ce-update-"+hashlib.sha256(row["root"].encode()).hexdigest()[:16]
                        directory=Path("/etc/systemd/system")
                        path_unit,service=base+".path",base+".service"
                        if (directory/path_unit).is_file():
                            if subprocess.run(["systemctl","is-active","--quiet",service]).returncode==0:
                                raise RuntimeError("Thelyn update is running; retry uninstall after it completes")
                            command("systemctl","disable","--now",path_unit)
                            for unit in (path_unit,service):
                                (directory/unit).unlink(missing_ok=True)
                            command("systemctl","daemon-reload")
                self.docker.remove_services(self.value["services"]["main"])
                plan["phase"] = "data"
                self.report(plan, "running", "Main containers removed")
            if plan["phase"] == "data":
                selected = {"external", "configuration", "data"} | options
                for row in self.value["volumes"]:
                    if row["kind"] in selected:
                        self.docker.remove_volume(row["name"])
                for row in self.value["files"]:
                    if row["kind"] in selected:
                        remove_path(row)
                for network in self.value["networks"]:
                    if self.docker.remove_network(network) is False:
                        if "turnback" in options or not self.value["services"]["turnback"]:
                            raise RuntimeError("Network is still in use: " + network)
                plan["phase"] = "finished"
            self.report(plan, "running", "All selected installation components removed; worker cleanup pending")
            return True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            # No raw stderr or environment/credentials in receipts.
            message = str(exc) if isinstance(exc, RuntimeError) else "Removal failed; deployment owner can retry"
            self.report(plan, "failed", message)
            return False


def command(*args):
    subprocess.run(list(args), check=True, stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE, timeout=60)


def service_names(state):
    suffix = hashlib.sha256(str(state).encode()).hexdigest()[:16]
    base = "thelyn-uninstall-" + suffix
    return base + ".path", base + ".service"


def validate_owner_state(state, value):
    state = Path(state)
    if (not state.is_absolute() or state.resolve() != state or len(state.parts) < 3
            or any(c.isspace() or c in "%$" for c in str(state))
            or any(state.is_relative_to(Path(p)) or Path(p).is_relative_to(state) for p in value["roots"])):
        raise ValueError("Choose a dedicated independent uninstall state directory")
    return state


def refresh(state, source_manifest):
    value = manifest(read_json(source_manifest))
    state = validate_owner_state(state, value)
    if read_json(state / "status.json")["status"] != "ready" or (state / "requests" / "request.json").exists():
        raise ValueError("Cannot change ownership after uninstall has been requested")
    write_json(state / "ownership.json", value)
    os.chmod(state / "ownership.json", 0o600)
    write_json(state / "inventory.json", inventory(value))


def setup(state, source_manifest, ui_uid, ui_gid, install_service):
    value = manifest(read_json(source_manifest))
    state = validate_owner_state(state, value)
    state.mkdir(mode=0o755)
    try:
        # Owner-controlled files are read-only to the web service. Only a
        # dedicated request mailbox is writable by its existing UID.
        os.chmod(state, 0o755)
        requests = state / "requests"
        requests.mkdir(mode=0o700)
        os.chown(requests, ui_uid, ui_gid)
        write_json(state / "ownership.json", value)
        os.chmod(state / "ownership.json", 0o600)
        write_json(state / "inventory.json", inventory(value))
        write_json(state / "status.json", {"status": "ready", "message": "Deployment owner configured"})
        if install_service:
            script = state / "worker.py"
            shutil.copyfile(__file__, script)
            os.chmod(script, 0o700)
            path_unit, service_unit = service_names(state)
            directory = Path("/etc/systemd/system")
            (directory / path_unit).write_text(
                "[Unit]\nDescription=Thelyn uninstall request\n"
                "[Path]\nPathExists=" + str(requests / "request.json") + "\nUnit=" + service_unit +
                "\n[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
            (directory / service_unit).write_text(
                "[Unit]\nDescription=Temporary Thelyn uninstall worker\n"
                "[Service]\nType=oneshot\nExecStart=/usr/bin/python3 " + str(script) +
                " run --state " + str(state) + "\nTimeoutStartSec=0\n", encoding="utf-8")
            (state / "systemd").touch(mode=0o600)
            command("systemctl", "daemon-reload")
            command("systemctl", "enable", "--now", path_unit)
        write_json(state / "available.json", {"automatic": install_service})
    except BaseException:
        # Preserve evidence rather than claiming the lifecycle is provisioned.
        write_json(state / "status.json", {"status": "failed", "message": "Owner setup incomplete"})
        raise


def finish(state):
    # The receipt is deliberately retained; the owner can inspect it after the UI disappears.
    requests = state / "requests"
    if requests.is_dir():
        (requests / "request.json").unlink(missing_ok=True)
        requests.rmdir()
    if (state / "systemd").exists():
        path_unit, service_unit = service_names(state)
        if (Path("/etc/systemd/system") / path_unit).exists():
            command("systemctl", "disable", "--now", path_unit)
        for unit in (path_unit, service_unit):
            (Path("/etc/systemd/system") / unit).unlink(missing_ok=True)
        command("systemctl", "daemon-reload")
        (state / "systemd").unlink()
        (state / "worker.py").unlink(missing_ok=True)
    for name in ("ownership.json", "inventory.json", "available.json", "active.json"):
        (state / name).unlink(missing_ok=True)


def run_request(state, retry=False):
    state = Path(state)
    value = manifest(read_json(state / "ownership.json"))
    path = state / "requests" / "request.json"
    if retry and (state / "active.json").exists():
        current = read_json(state / "active.json")
        options, agents = set(current["options"]), set(current["confirmed"])
    else:
        queued = read_json(path)
        # Consume this request even on a validation error, so the path unit
        # will not continuously start a failed job.
        path.unlink()
        options, agents = request(queued, fingerprint(inventory(value)))
    done = Worker(state, value).execute(options, agents)
    if done:
        try:
            receipt = read_json(state / "status.json")
            finish(state)
            receipt["status"] = "completed"
            receipt["message"] = "All selected installation components and worker removed"
            write_json(state / "status.json", receipt)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            write_json(state / "status.json", {"status": "failed", "phase": "worker_cleanup",
                                               "message": "Installation removed; worker cleanup needs owner retry"})
            return False
    return done


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("setup", help="Register exact ownership as the deployment owner")
    create.add_argument("--state", required=True)
    create.add_argument("--manifest", required=True)
    create.add_argument("--ui-uid", type=int, default=10001)
    create.add_argument("--ui-gid", type=int, default=10001)
    create.add_argument("--systemd", action="store_true", help="Install an independent systemd path/worker")
    update = sub.add_parser("refresh", help="Update declared ownership before any uninstall request")
    update.add_argument("--state", required=True)
    update.add_argument("--manifest", required=True)
    run = sub.add_parser("run", help="Run confirmed removal, including without the main container")
    run.add_argument("--state", required=True)
    run.add_argument("--retry", action="store_true")
    local = sub.add_parser("local-request", help="Preview/confirm a local owner request without the UI")
    local.add_argument("--state", required=True)
    for option in sorted(OPTIONS):
        local.add_argument("--" + option, action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "setup":
            setup(args.state, args.manifest, args.ui_uid, args.ui_gid, args.systemd)
            return 0
        if args.command == "refresh":
            refresh(args.state, args.manifest)
            return 0
        if args.command == "local-request":
            state = Path(args.state)
            value = manifest(read_json(state / "ownership.json"))
            agents = sorted(Docker(value).roster())
            options = [option for option in sorted(OPTIONS) if getattr(args, option)]
            print(json.dumps({"installation": inventory(value), "agents": agents, "options": options}, indent=2))
            if input("Are you sure? Thelyn will be uninstalled. Type uninstall to continue: ") != "uninstall":
                return 1
            write_json(state / "requests" / "request.json", {
                "inventory": fingerprint(inventory(value)), "agents": agents, "options": options})
            if read_json(state / "available.json")["automatic"]:
                return 0
            return 0 if run_request(state) else 2
        return 0 if run_request(args.state, args.retry) else 2
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("Uninstall not completed; inspect owner state and retry if appropriate", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
