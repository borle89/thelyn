"""Inventory and restart of deployed services in one configured Compose project."""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlencode

from .docker import Docker, DockerError, FULL_ID, STATES
from .targets import current_target

PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
PROJECT = "com.docker.compose.project"
SERVICE = "com.docker.compose.service"
ONEOFF = "com.docker.compose.oneoff"


class Compose:
    def __init__(self, docker: Docker, project: str | None = None):
        self.docker = docker
        target = current_target("docker")
        self.project = (target.get("compose_project") if target is not None else
                        project if project is not None else os.environ.get("HOMELAB_COMMANDER_COMPOSE_PROJECT"))
        if not isinstance(self.project, str) or not PROJECT_NAME.fullmatch(self.project):
            raise DockerError("Configure a valid local Compose project name")

    def _service_records(self):
        query = urlencode({"all": "1", "filters": json.dumps({"label": [f"{PROJECT}={self.project}"]})})
        records = self.docker._request("GET", f"/containers/json?{query}", (200,))
        if not isinstance(records, list):
            raise DockerError("Invalid Docker container list")
        services = {}
        for record in records:
            labels = record.get("Labels") if isinstance(record, dict) else None
            if (not isinstance(labels, dict) or labels.get(PROJECT) != self.project
                    or labels.get(ONEOFF) not in ("False", "false")):
                continue
            service, cid = labels.get(SERVICE), record.get("Id")
            if (not isinstance(service, str) or not SERVICE_NAME.fullmatch(service)
                    or not isinstance(cid, str) or not FULL_ID.fullmatch(cid)):
                raise DockerError("Invalid Compose service metadata")
            state = record.get("State")
            state = state if isinstance(state, str) and state in STATES else "unknown"
            bucket = services.setdefault(service, {})
            if cid in bucket and bucket[cid] != state:
                raise DockerError("Conflicting Compose replica status")
            bucket[cid] = state
        return services

    def _inventory(self):
        return {service: set(records) for service, records in self._service_records().items()}

    def service_detail(self, service):
        if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service):
            raise DockerError("Invalid Compose service name")
        records = self._service_records().get(service)
        if not records:
            raise DockerError("No deployed containers for that Compose service")
        return {
            "service": service,
            "replicas": len(records),
            "running": sum(state == "running" for state in records.values()),
            "containers": [{"id": cid, "state": state} for cid, state in sorted(records.items())],
        }

    def list_services(self):
        return [{"service": service, "containers": len(ids)}
                for service, ids in sorted(self._inventory().items())]

    def change_service_running(self, service, action):
        if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service):
            raise DockerError("Invalid Compose service name")
        if action not in ("start", "stop"):
            raise DockerError("Invalid Compose service action")
        ids = self._inventory().get(service)
        if not ids:
            raise DockerError("No deployed containers for that Compose service")

        def reached(view):
            if action == "start":
                return view["running"] is True and view["state"] == "running"
            return view["running"] is False and view["state"] in ("created", "exited")

        def confirm_membership():
            if self._inventory().get(service) != ids:
                raise DockerError("Compose service membership changed")

        try:
            changed = 0
            for cid in sorted(ids):
                view = self.docker.inspect(cid)
                if view["id"] != cid:
                    raise DockerError("Docker replica identity mismatch")
                if reached(view):
                    continue
                confirm_membership()
                operation = self.docker.start if action == "start" else self.docker.stop
                result = operation(cid)
                if result["id"] != cid or not reached(result):
                    raise DockerError("Compose service replica state not confirmed")
                changed += 1
            confirm_membership()
            for cid in sorted(ids):
                view = self.docker.inspect(cid)
                if view["id"] != cid or not reached(view):
                    raise DockerError("Compose service state changed during readback")
            confirm_membership()
        except DockerError:
            raise DockerError("Compose service outcome not confirmed; inspect before retrying") from None
        return {"service": service, "containers": len(ids), "running": action == "start",
                "changed": changed}

    def restart_service(self, service):
        if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service):
            raise DockerError("Invalid Compose service name")
        ids = self._inventory().get(service)
        if not ids:
            raise DockerError("No deployed containers for that Compose service")
        try:
            for cid in sorted(ids):
                self.docker._request("POST", f"/containers/{cid}/restart?t=10", (204,), decode=False)
            if (self._inventory().get(service) != ids
                    or not all(self.docker.inspect(cid)["running"] for cid in sorted(ids))):
                raise DockerError("Compose service state changed during restart")
        except DockerError:
            raise DockerError("Compose restart outcome not confirmed; check service status") from None
        return {"service": service, "containers": len(ids), "running": True}

    def _lifecycle_command(self):
        target = current_target("docker")
        path = target.get("compose_file") if target else os.environ.get("HOMELAB_COMMANDER_COMPOSE_FILE")
        endpoint = target.get("socket") if target else os.environ.get("HOMELAB_COMMANDER_DOCKER_SOCKET")
        if target and "host" in target:
            return ["docker", "--host", "unix://" + target["remote_socket"], "compose",
                    "--project-name", self.project, "--file", target["compose_file"]]
        # Compose must act on the same local Engine as inventory/readback.
        if not path or not endpoint or not os.path.isabs(path) or not os.path.isabs(endpoint):
            raise DockerError("Configure a local Docker socket and an absolute Compose file path")
        if not os.path.isfile(path):
            raise DockerError("Configured Compose file unavailable")
        return ["docker", "--host", "unix://" + endpoint, "compose", "--project-name", self.project,
                "--file", path]

    @staticmethod
    def _run_compose(command, stages, *, capture=False):
        import subprocess
        target = current_target("docker")
        if target and "host" in target:
            config_json = stages == ["config", "--format", "json"]
            config_hash = (len(stages) == 3 and stages[:2] == ["config", "--hash"]
                           and isinstance(stages[2], str) and SERVICE_NAME.fullmatch(stages[2]))
            apply = (not capture and stages in (["up", "--detach", "--wait", "--wait-timeout", "35", "--no-build", "--pull", mode] for mode in ("always", "missing", "never")))
            update = (not capture and len(stages) == 12
                      and stages[:10] == ["up", "--detach", "--wait", "--wait-timeout", "35", "--no-deps", "--no-build", "--pull", "never", "--scale"]
                      and isinstance(stages[11], str) and SERVICE_NAME.fullmatch(stages[11])
                      and isinstance(stages[10], str)
                      and re.fullmatch(re.escape(stages[11]) + r"=[1-9][0-9]*", stages[10]) is not None)
            if not ((capture and (config_json or config_hash)) or apply or update or (not capture and stages == ["down"])):
                raise DockerError("Remote Compose operation unavailable")
            from .remote_compose import run
            output = run(target, [*command, *stages])
            return output.encode() if capture else None
        try:
            result = subprocess.run([*command, *stages], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, check=True, timeout=100)
        except (OSError, subprocess.SubprocessError):
            raise DockerError("Compose operation did not complete") from None
        return result.stdout if capture else None

    def _running_images(self):
        images = {}
        for service, records in self._service_records().items():
            ids = set()
            for cid in records:
                view, raw = self.docker._inspect(cid)
                image = raw.get("Image")
                if not view["running"] or not isinstance(image, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
                    raise DockerError("Existing Compose replicas must be running to identify their rollback images")
                ids.add(image)
            if len(ids) != 1:
                raise DockerError("Existing Compose replicas use different images")
            images[service] = ids.pop()
        return images

    def _config_services(self, command):
        try:
            model = json.loads(self._run_compose(command, ["config", "--format", "json"], capture=True))
            services = model["services"]
            if not isinstance(services, dict) or not services:
                raise TypeError("expected nonempty services")
            return set(services)
        except (ValueError, KeyError, TypeError):
            raise DockerError("Unable to read Compose project services") from None

    def stack_status(self):
        configured = self._config_services(self._lifecycle_command())
        observed = self._service_records()
        return {"project": self.project, "configured_services": sorted(configured),
                "deployed": {name: {"replicas": len(states),
                                    "running": sum(state == "running" for state in states.values())}
                             for name, states in sorted(observed.items())},
                "not_deployed": sorted(configured - observed.keys()),
                "unexpected_services": sorted(observed.keys() - configured)}

    def apply_stack(self, images=None, refresh=False):
        """Apply the operator's Compose project, restoring known running images on update failure."""
        from pathlib import Path
        import tempfile
        from contextlib import nullcontext

        from .docker_images import reference_for

        if images is None:
            images = {}
        if not isinstance(images, dict) or any(not isinstance(service, str) or not SERVICE_NAME.fullmatch(service)
                                               for service in images):
            raise DockerError("Select valid Compose service names")
        replacements = {service: reference_for(image)[0] for service, image in images.items()}
        command = self._lifecycle_command()
        services = self._config_services(command)
        if set(replacements) - services:
            raise DockerError("Select a service in the configured Compose project")
        before = self._running_images()
        if before and set(before) != services:
            raise DockerError("Compose service membership changed; image-only rollback cannot restore it")
        target = current_target("docker")
        with (nullcontext(None) if target and "host" in target else tempfile.TemporaryDirectory()) as work:
            def activate(name, overrides, args):
                if not overrides:
                    self._run_compose(command, args)
                    return
                override = {"services": {service: {"image": ref}
                                          for service, ref in overrides.items()}}
                if target and "host" in target:
                    from .remote_compose import staged_override
                    with staged_override(target, override) as path:
                        self._run_compose([*command, "--file", path], args)
                else:
                    path = Path(work) / (name + ".json")
                    path.write_text(json.dumps(override), encoding="utf-8")
                    self._run_compose([*command, "--file", str(path)], args)

            start = ["up", "--detach", "--wait", "--wait-timeout", "35", "--no-build"]
            try:
                activate("update", replacements, [*start, "--pull", "always" if refresh else "missing"])
                after = self._running_images()
                if set(after) != services:
                    raise DockerError("Compose service readback incomplete")
                return {"project": self.project, "outcome": "applied", "images": after}
            except DockerError:
                if not before:
                    raise DockerError("Initial Compose deployment failed; inspect before retrying") from None
                try:
                    activate("rollback", before, [*start, "--pull", "never"])
                    if self._running_images() != before:
                        raise DockerError("Previous images not restored")
                except DockerError:
                    raise DockerError("Compose update failed and rollback could not be verified") from None
                return {"project": self.project, "outcome": "rolled_back", "images": before}

    def update_service(self, **args):
        from .compose_update import update_service
        return update_service(self, **args)

    def remove_stack(self):
        """Remove the configured Compose project, retaining volumes and images."""
        self._run_compose(self._lifecycle_command(), ["down"])
        if self._service_records():
            raise DockerError("Compose teardown outcome not confirmed")
        return {"project": self.project, "outcome": "removed"}
