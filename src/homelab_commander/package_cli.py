"""Deterministic Compose package selection, start, and rollback (no MCP required)."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

_COMPONENT_ENV = {"mcp": "COMMANDER_MCP_IMAGE", "agent": "COMMANDER_AGENT_IMAGE"}
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
_REVISION = re.compile(r"[a-f0-9]{40}")


class PackageError(RuntimeError):
    """Package operation failed before an unverified version was selected."""


class Packages:
    def __init__(self, path: Path, compose: Path | list[Path], *, owner=None):
        self.owner=owner
        self.path = path
        self.compose = (compose,) if isinstance(compose, Path) else tuple(compose)

    def _read(self):
        try:
            state = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict) or set(state) - set(_COMPONENT_ENV):
            raise PackageError("invalid package state")
        for record in state.values():
            if (not isinstance(record, dict) or not {"current", "previous"} <= record.keys() <= {"current", "previous", "current_id", "previous_id"}
                    or not isinstance(record["current"], str)
                    or not _IMAGE.fullmatch(record["current"])
                    or (record["previous"] is not None
                        and (not isinstance(record["previous"], str) or not _IMAGE.fullmatch(record["previous"])))):
                raise PackageError("invalid package version record")
            if any(value is not None and (not isinstance(value, str) or not _IMAGE_ID.fullmatch(value))
                   for value in (record.get("current_id"), record.get("previous_id"))):
                raise PackageError("invalid package image ID")
        return state

    def _write(self, state):
        fd, scratch = tempfile.mkstemp(prefix=".commander-packages-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                if self.owner is not None:
                    os.fchown(stream.fileno(), *self.owner)
                json.dump(state, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(scratch, self.path)
        finally:
            Path(scratch).unlink(missing_ok=True)

    @contextlib.contextmanager
    def _locked(self):
        with self.path.with_name(self.path.name + ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _compose(self, component, image, *arguments):
        env = {**os.environ, _COMPONENT_ENV[component]: image}
        files = [entry for path in self.compose for entry in ("-f", str(path))]
        subprocess.run(["docker", "compose", *files, *arguments, component],
                       env=env, check=True)

    @staticmethod
    def _identity(image):
        result = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
        if result.returncode:
            return None
        image_id = result.stdout.strip()
        if not _IMAGE_ID.fullmatch(image_id):
            raise PackageError("Docker did not return an image ID")
        return image_id

    @staticmethod
    def _local_identity(image, revision):
        result = subprocess.run(["docker", "image", "inspect", "--format", "{{json .}}", image],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
        if result.returncode:
            raise PackageError("the PR image is not present on this Docker host")
        try:
            inspected = json.loads(result.stdout)
            image_id = inspected["Id"]
            actual_revision = inspected["Config"]["Labels"]["org.opencontainers.image.revision"]
        except (ValueError, KeyError, TypeError):
            raise PackageError("local image is missing its ID or revision label") from None
        if not isinstance(image_id, str) or not _IMAGE_ID.fullmatch(image_id):
            raise PackageError("Docker did not return an image ID")
        if actual_revision != revision:
            raise PackageError("local image does not match the expected PR commit")
        return image_id

    def _exact_reference(self, image, expected):
        # Compose passes its service image reference to Engine. Pass the content ID
        # rather than a mutable tag, even when the tag currently identifies these bytes.
        image_id = expected if expected is not None else self._identity(image)
        if image_id is None or self._identity(image_id) != image_id:
            raise PackageError("the selected image is not present under its recorded image ID")
        return image_id

    def update(self, component, image, *, local=False, expected_revision=None):
        if component not in _COMPONENT_ENV or not isinstance(image, str) or not _IMAGE.fullmatch(image):
            raise PackageError("expected a component and valid image reference")
        if local:
            if not isinstance(expected_revision, str) or not _REVISION.fullmatch(expected_revision):
                raise PackageError("local install/update requires the exact 40-character PR commit")
        elif expected_revision is not None:
            raise PackageError("--expected-revision requires --local")
        with self._locked():
            state = self._read()
            before = state.get(component)
            old_id = (before.get("current_id") or self._identity(before["current"])) if before else None
            if local:
                current_id = self._local_identity(image, expected_revision)
            else:
                self._compose(component, image, "pull")  # unavailable packages do not change selection
                current_id = self._identity(image)
                if current_id is None:
                    raise PackageError("pulled package is not present locally")
            if before is None or before["current"] != image or old_id != current_id:
                state[component] = {"current": image, "current_id": current_id,
                                    "previous": before["current"] if before else None, "previous_id": old_id}
                self._write(state)
            elif before.get("current_id") is None:
                before["current_id"] = current_id
                self._write(state)
            return state[component]

    def rollback(self, component, *, local=False):
        if component not in _COMPONENT_ENV:
            raise PackageError("unknown component")
        with self._locked():
            state = self._read()
            before = state.get(component)
            if before is None or before["previous"] is None:
                raise PackageError("no previous version recorded for this component")
            previous = before["previous"]
            previous_id = before.get("previous_id")
            if previous_id is None:
                raise PackageError("no exact image was recorded for the previous version")
            if not local and self._identity(previous) is None and self._identity(previous_id) != previous_id:
                self._compose(component, previous, "pull")
            self._exact_reference(previous, previous_id)
            state[component] = {"current": previous, "current_id": previous_id,
                                "previous": before["current"], "previous_id": before.get("current_id")}
            self._write(state)
            return state[component]

    def run(self, component):
        with self._locked():
            state = self._read()
            if component not in state:
                raise PackageError("install or select this component before starting it")
            entry = state[component]
            image = self._exact_reference(entry["current"], entry.get("current_id"))
        self._compose(component, image, "run", "--rm", "-T", "--no-deps", "--pull", "never")


    def _update_companions(self, identity):
        """Refresh only configured same-image delivery/History companions.

        The core health and selection are already committed. A companion
        is its own result, never a new backup, approval or rollback trigger.
        """
        names = ("webhook-out", "history")
        files = [entry for path in self.compose for entry in ("-f", str(path))]
        env = {**os.environ, _COMPONENT_ENV["mcp"]: identity}
        compose = ["docker", "compose", *files]
        try:
            rendered = json.loads(subprocess.check_output(
                [*compose, "config", "--format", "json"], text=True, env=env,
                stderr=subprocess.DEVNULL, timeout=15))
            services = rendered["services"]
            if not isinstance(services, dict):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return {name: {"status": "unconfirmed", "reason": "compose_config_unavailable"}
                    for name in names}
        results = {}
        for name in names:
            if name not in services:
                results[name] = {"status": "not_configured"}
                continue
            service = services[name]
            # Require the rendered service to use exactly the already selected
            # immutable Core package image. Never replace a custom image or infer
            # a service from a similar name.
            if not isinstance(service, dict) or service.get("image") != identity:
                results[name] = {"status": "not_same_package"}
                continue
            try:
                subprocess.run([*compose, "up", "-d", "--no-deps", "--pull", "never", name],
                               env=env, check=True, timeout=60, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            except (OSError, ValueError, subprocess.SubprocessError):
                results[name] = {"status": "unconfirmed", "reason": "recreate_failed"}
                continue
            try:
                cid = subprocess.check_output([*compose, "ps", "-q", name],
                                              text=True, env=env, stderr=subprocess.DEVNULL, timeout=15).strip()
                if not re.fullmatch(r"[a-f0-9]{12,64}", cid):
                    raise ValueError
                actual = subprocess.check_output(
                    ["docker", "inspect", "-f", "{{.Image}} {{.State.Running}}", cid],
                    text=True, stderr=subprocess.DEVNULL, timeout=15).split()
                if actual != [identity, "true"]:
                    raise ValueError
            except (OSError, ValueError, subprocess.SubprocessError):
                results[name] = {"status": "unconfirmed", "reason": "running_image_unconfirmed"}
            else:
                results[name] = {"status": "updated", "image_id": identity}
        return results

    def update_live(self, image):
        """Switch MCP, then refresh confirmed same-package workers separately."""
        if not isinstance(image, str) or not _IMAGE.fullmatch(image) or not re.search(r"@sha256:[a-f0-9]{64}$", image):
            raise PackageError("expected an immutable image reference")
        with self._locked():
            state = self._read()
            before = state.get("mcp")
            if before is None:
                raise PackageError("initialize package selection before enabling live updates")
            old = self._exact_reference(before["current"], before.get("current_id"))

            def activate(identity):
                self._compose("mcp", identity, "up", "-d", "--no-deps", "--pull", "never",
                              "--wait", "--wait-timeout", "45")
                files = [entry for path in self.compose for entry in ("-f", str(path))]
                env = {**os.environ, _COMPONENT_ENV["mcp"]: identity}
                cid = subprocess.check_output(["docker", "compose", *files, "ps", "-q", "mcp"],
                                              text=True, env=env, timeout=15).strip()
                if not re.fullmatch(r"[a-f0-9]{12,64}", cid):
                    raise PackageError("unable to identify running MCP container")
                actual = subprocess.check_output(
                    ["docker", "inspect", "-f", "{{.Image}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", cid],
                    text=True, timeout=15).split()
                if actual != [identity, "healthy"]:
                    raise PackageError("MCP image or health check not confirmed")

            self._compose("mcp", image, "pull")
            new = self._exact_reference(image, None)
            try:
                activate(new)
                state["mcp"] = {"current": image, "current_id": new,
                                "previous": before["current"], "previous_id": old}
                self._write(state)
            except (OSError, ValueError, PackageError, subprocess.SubprocessError):
                try:
                    activate(old)
                except (OSError, ValueError, PackageError, subprocess.SubprocessError):
                    return {"status": "rollback_failed"}
                return {"status": "rolled_back"}
            companions = self._update_companions(new)
            return {"status": "healthy", "image_id": new, "companions": companions}

    def status(self):
        with self._locked():
            return self._read()



def self_update_operations(env):
    spool = env.get("HOMELAB_COMMANDER_SELF_UPDATE_QUEUE")
    repository = env.get("HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY")
    if not spool or not repository:
        return None
    if not Path(spool).is_absolute() or not _IMAGE.fullmatch(repository) or "@" in repository:
        raise PackageError("invalid self-update configuration")
    request = Path(spool)

    def validate(args):
        return set(args) == {"digest"} and isinstance(args["digest"], str) and bool(_IMAGE_ID.fullmatch(args["digest"]))

    def submit(digest):
        from .docker import DOCKER_TARGETS_ENV, Docker, DockerError, read_docker_targets
        from .docker_images import pull_image
        from .targets import target_context

        from .webhook_self_update import record
        def fail(reason):
            outcome = {"status": "failed_before_switch", "phase": "image_prefetch",
                       "reason": reason}
            record(request, digest, None, outcome)
            return outcome

        queue = Packages(request, ())
        with queue._locked():
            if request.exists() or request.with_suffix(".running").exists():
                return {"status": "busy"}

        # The standard CE host worker owns both image flavors. Use the same signed
        # public selection and durable queue, but do not require a Docker socket
        # in the service merely to hand a job to the existing host administrator.
        from . import public_update
        if env.get("HOMELAB_COMMANDER_SELF_UPDATE_MODE") == public_update.STANDARD:
            try:
                channel, version = public_update.selected(env)
                selected = public_update.evidence(version, expected_channel=channel)
                if selected["http"]["digest"] != digest or public_update.selected(env,channel,version)!=(channel,version):
                    return fail("digest_not_in_selected_channel")
            except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError):
                return fail("selected_channel_unavailable")
            with queue._locked():
                if request.exists() or request.with_suffix(".running").exists():
                    return {"status":"busy"}
                job={"status":"queued","image":repository+"@"+digest,"version":version,"channel":channel}
                queue._write(job)
                return job

        # The updater only switches the local Thelyn engine. Never fall back
        # to another named Docker target or infer a backend from the caller.
        image = repository + "@" + digest
        try:
            if env.get(DOCKER_TARGETS_ENV):
                target = read_docker_targets(env).get("local", {})
            else:
                target = {"socket": env.get("HOMELAB_COMMANDER_DOCKER_SOCKET")}
            if not target.get("socket") or "url" in target:
                return fail("local_docker_unavailable")
            with target_context("docker", target):
                from . import release_channels, __version__
                if (release_channels.public_catalog_url()
                        and repository == release_channels.PUBLIC_REGISTRY_REPOSITORY):
                    # Resolve the selected published tag via the same read-only
                    # Docker distribution API; only the requested pinned digest
                    # of a newer selected release can enter the existing queue.
                    from .release_check import installed_commander, version_key
                    from .tune_docker import registry_descriptor
                    from .host_client import HostClientError
                    import sqlite3
                    try:
                        channel_actions = release_channels.actions(env)
                        state = channel_actions["status"]() if channel_actions else {}
                        chosen = state.get("versions", {}).get(state.get("channel"))
                        installed = installed_commander(env, __version__)
                        current = version_key(installed)
                        if (state.get("status") != "fresh" or chosen is None or current is None
                                or version_key(chosen["version"]) <= current):
                            return fail("no_newer_release_in_selected_channel")
                        # The established package image tags use -https for
                        # the HTTPS flavor. Preserve the running package flavor.
                        running = env.get("HOMELAB_COMMANDER_RUNNING_IMAGE", "")
                        suffix = "-https" if running.endswith("-https") else ""
                        descriptor = registry_descriptor(Docker(), repository + ":" + chosen["tag"] + suffix)
                        if descriptor["digest"] != digest:
                            return fail("digest_not_in_selected_channel")
                        if channel_actions["status"]().get("channel") != state.get("channel"):
                            return fail("selected_channel_changed")
                    except (DockerError, HostClientError, OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                        return fail("selected_channel_unavailable")
                pull_image(Docker(), image)
        except DockerError:
            return fail("image_not_confirmed")

        # Network work stays outside the queue lock, so status calls can still
        # run during a pull. Do not overwrite any job accepted in the meantime.
        with queue._locked():
            if request.exists() or request.with_suffix(".running").exists():
                return {"status": "busy"}
            job = {"status": "queued", "image": image}
            queue._write(job)
            return job

    def status():
        with Packages(request, ())._locked():
            for path in (request.with_suffix(".running"), request, request.with_suffix(".result")):
                if path.exists():
                    return json.loads(path.read_text())
            return {"status": "idle"}

    return {
        "read": (("status", "Read the self-update job status.", status, {}, {}, lambda args: not args),),
        "write": (("submit", "Stage the pinned image on local Docker, then queue an MCP package update.",
                   submit, {"digest": {"type": "string", "pattern": "^sha256:[a-f0-9]{64}$"}}, {}, validate),),
    }


def run_update_job(packages, request, repository, *, pre_update=None, queue_owner=None):
    running = request.with_suffix(".running")
    result = request.with_suffix(".result")
    queue = Packages(request, ())
    with queue._locked():
        if running.exists() or not request.exists():
            return {"status": "not_started"}
        job = json.loads(request.read_text())
        image = job["image"]
        if not image.startswith(repository + "@") or not _IMAGE_ID.fullmatch(image.rsplit("@", 1)[-1]):
            raise PackageError("unexpected update image")
        os.replace(request, running)
        Packages(running, (), owner=queue_owner)._write({**job, "status": "running"})
    old = None
    try:
        old = packages.status().get("mcp", {}).get("current_id")
    except (OSError, ValueError, PackageError):
        pass
    try:
        # Only the explicitly configured Turnback integration performs this
        # pre-update action. Existing update jobs are unchanged otherwise.
        backup = pre_update() if pre_update is not None else {"status": "not_registered"}
        if backup["status"] in ("confirmed", "not_registered"):
            outcome = packages.update_live(image)
        else:
            outcome = {"status": "failed_before_switch", "phase": "turnback_backup",
                       "reason": "backup_not_confirmed"}
    except (OSError, ValueError, KeyError, TypeError, PackageError, subprocess.SubprocessError):
        outcome = {"status": "failed_before_switch"}
    with queue._locked():
        from .webhook_self_update import record
        record(request, image.rsplit("@", 1)[-1], old, outcome)
        Packages(result, (), owner=queue_owner)._write({"image": image, **outcome})
        running.unlink()
    return outcome


def main(argv=None):
    cli = argparse.ArgumentParser(prog="thelyn-package")
    cli.add_argument("--state", required=True, type=Path)
    cli.add_argument("--compose", required=True, type=Path, action="append",
                     help="Compose manifest; repeat in override order for overlays")
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("install", "update", "rollback", "run"):
        entry = commands.add_parser(action)
        entry.add_argument("component", choices=_COMPONENT_ENV)
        if action in ("install", "update"):
            entry.add_argument("image")
            entry.add_argument("--expected-revision")
        if action == "run":
            entry.add_argument("--without-recovery", action="store_true",
                               help="start the selected image without the automatic MCP probe")
        if action in ("install", "update", "rollback"):
            entry.add_argument("--local", action="store_true", help="use only images already on this Docker host")
    commands.add_parser("status")
    worker = commands.add_parser("process-update")
    worker.add_argument("--queue", required=True, type=Path)
    worker.add_argument("--repository", required=True)
    worker.add_argument("--turnback-state", type=Path, help="Optional shared Turnback state; request a fresh pre-update backup")
    worker.add_argument("--turnback-timeout", type=int, default=3600)
    args = cli.parse_args(argv)
    packages = Packages(args.state, args.compose)
    try:
        if args.action == "process-update":
            pre_update = None
            if args.turnback_state is not None:
                from .web_turnback import Turnback
                if args.turnback_timeout <= 0:
                    raise ValueError("invalid Turnback timeout")
                pre_update = lambda: Turnback(args.turnback_state).pre_update(args.turnback_timeout)
            result = run_update_job(packages, args.queue, args.repository, pre_update=pre_update)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.action == "run":
            if args.component == "mcp" and not args.without_recovery:
                from .package_recovery import Recovery

                outcome = Recovery(packages).run_check(repair=True)
                if outcome["status"] != "healthy":
                    print("Thelyn startup recovery: " + outcome["status"], file=sys.stderr)
            packages.run(args.component)
            return 0
        if args.action in ("install", "update"):
            result = packages.update(args.component, args.image, local=args.local,
                                     expected_revision=args.expected_revision)
        elif args.action == "rollback":
            result = packages.rollback(args.component, local=args.local)
        else:
            result = packages.status()
    except (OSError, ValueError, PackageError, subprocess.SubprocessError) as error:
        cli.exit(1, f"Thelyn package operation failed: {error}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
