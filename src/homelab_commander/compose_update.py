"""Manual, scoped image replacement for one configured Compose service."""
import json
from pathlib import Path
import re
import tempfile
from contextlib import ExitStack

from .targets import current_target

from .compose import PROJECT_NAME, SERVICE_NAME, PROJECT, SERVICE, ONEOFF
from .docker import DockerError, FULL_ID
from .docker_images import pull_image, reference_for
from .tune_docker import _reference

_HASH = re.compile(r"[a-f0-9]{64}")
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
_CONFIG_HASH = "com.docker.compose.config-hash"
_REPLICA = "com.docker.compose.container-number"


def valid_update(args):
    return (set(args) == {"project", "service", "expected_containers", "expected_image_id", "reference"}
            and isinstance(args["project"], str) and PROJECT_NAME.fullmatch(args["project"]) is not None
            and isinstance(args["service"], str) and SERVICE_NAME.fullmatch(args["service"]) is not None
            and isinstance(args["expected_containers"], list) and bool(args["expected_containers"])
            and all(isinstance(cid, str) and FULL_ID.fullmatch(cid) for cid in args["expected_containers"])
            and len(set(args["expected_containers"])) == len(args["expected_containers"])
            and isinstance(args["expected_image_id"], str) and _IMAGE_ID.fullmatch(args["expected_image_id"]) is not None
            and isinstance(args["reference"], str))


def _mounts(raw):
    mounts = raw.get("Mounts")
    if not isinstance(mounts, list):
        raise DockerError("Compose mounts unavailable")
    fingerprints = set()
    for mount in mounts:
        if not isinstance(mount, dict) or not isinstance(mount.get("Destination"), str):
            raise DockerError("Compose mount identity unavailable")
        fingerprints.add(tuple(str(mount.get(key)) for key in ("Type", "Destination", "Name", "Source", "RW")))
    return fingerprints


def _instances(compose, service, ids):
    instances = {}
    for cid in sorted(ids):
        view, raw = compose.docker._inspect(cid)
        config = raw.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        image, reference = raw.get("Image"), config.get("Image") if isinstance(config, dict) else None
        if (view["id"] != cid or not view["running"] or view["state"] != "running"
                or not isinstance(image, str) or not _IMAGE_ID.fullmatch(image)
                or not isinstance(reference, str) or not isinstance(labels, dict)
                or labels.get(PROJECT) != compose.project or labels.get(SERVICE) != service
                or labels.get(ONEOFF) not in ("False", "false")):
            raise DockerError("Selected running Compose replica identity changed")
        number = labels.get(_REPLICA)
        if not isinstance(number, str) or not number.isdigit() or number in instances:
            raise DockerError("Compose replica number not confirmed")
        instances[number] = {"id": cid, "image": image, "reference": reference,
                             "config_hash": labels.get(_CONFIG_HASH), "mounts": _mounts(raw),
                             "health": view.get("health")}
    return instances


def _hash(compose, command, service):
    try:
        lines = compose._run_compose(command, ["config", "--hash", service], capture=True).decode().splitlines()
        values = [line.split() for line in lines if line.strip()]
        if len(values) != 1 or len(values[0]) != 2 or values[0][0] != service or not _HASH.fullmatch(values[0][1]):
            raise ValueError
        return values[0][1]
    except (ValueError, UnicodeError, AttributeError):
        raise DockerError("Selected Compose service configuration hash not confirmed") from None


def update_service(compose, *, project, service, expected_containers, expected_image_id, reference):
    """Apply one immutable image via the existing selected Compose adapter.

    This does not save desired config, trigger an automatic rollback, alter scale,
    run a stack-wide command or make an automatic second attempt.
    """
    args = dict(project=project, service=service, expected_containers=expected_containers,
                expected_image_id=expected_image_id, reference=reference)
    if not valid_update(args) or project != compose.project:
        raise DockerError("Select the exact configured Compose project and service")
    target_ref, pinned = reference_for(reference)
    if not pinned:
        raise DockerError("Select an immutable repository digest for this service update")
    command = compose._lifecycle_command()
    if service not in compose._config_services(command):
        raise DockerError("Selected service not in configured Compose project")
    before = compose._service_records()
    ids = set(expected_containers)
    if set(before.get(service, {})) != ids:
        raise DockerError("Selected service membership changed; check again")
    observed = _instances(compose, service, ids)
    refs = {item["reference"] for item in observed.values()}
    if len(refs) != 1 or {item["image"] for item in observed.values()} != {expected_image_id}:
        raise DockerError("Selected service image or reference changed; check again")
    old_ref = next(iter(refs))
    current_ref, _ = _reference(old_ref)
    current_repo = current_ref.rsplit("@", 1)[0] if "@" in current_ref else current_ref.rsplit(":", 1)[0]
    if current_repo != target_ref.rsplit("@", 1)[0]:
        raise DockerError("Selected digest does not belong to the deployed service repository")
    unrelated = {name: records for name, records in before.items() if name != service}

    def confirmation():
        records = compose._service_records()
        if records != before or _instances(compose, service, ids) != observed:
            raise DockerError("Compose deployment changed during update preparation; check again")

    with ExitStack() as stack:
        target = current_target("docker")
        remote = target and "host" in target
        work = None if remote else stack.enter_context(tempfile.TemporaryDirectory())
        def override(name, image):
            value = {"services": {service: {"image": image}}}
            if remote:
                from .remote_compose import staged_override
                path = stack.enter_context(staged_override(target, value))
            else:
                path = Path(work) / (name + ".json")
                path.write_text(json.dumps(value), encoding="utf-8")
            return [*command, "--file", str(path)]

        baseline = override("observed", old_ref)
        baseline_hash = _hash(compose, baseline, service)
        if any(item["config_hash"] != baseline_hash for item in observed.values()):
            raise DockerError("Configured service differs from deployed configuration; image-only update not confirmed")
        confirmation()
        # The existing pull path uses scoped registry credentials and confirms
        # exact local image identity before any container is recreated.
        report = {"project": project, "service": service, "reference": target_ref,
                  "previous_image_id": expected_image_id, "requested_image_id": None,
                  "previous_containers": sorted(ids)}
        try:
            if remote:
                from .remote_compose import pull_remote_image
                pulled = pull_remote_image(target, target_ref)
            else:
                pulled = pull_image(compose.docker, target_ref)
        except DockerError:
            return {**report, "outcome": "not_applied", "reason": "image_pull_unconfirmed"}
        new_image_id = pulled["image_id"]
        if pulled["reference"] != target_ref or not _IMAGE_ID.fullmatch(new_image_id):
            raise DockerError("Selected immutable Docker image not confirmed")
        report["requested_image_id"] = new_image_id
        confirmation()
        if _hash(compose, baseline, service) != baseline_hash:
            raise DockerError("Configured service changed during update preparation; check again")
        if new_image_id == expected_image_id:
            return {**report, "outcome": "already_running", "containers": sorted(ids),
                    "unrelated_services_unchanged": True, "mounts_preserved": True}

        selected = override("selected", target_ref)
        # Both --no-deps and the explicit service are essential. Preserve the
        # observed replica count and never pull another tag during activation.
        from .web_progress import emit
        emit(phase="install")
        command_ok = True
        try:
            compose._run_compose(selected, ["up", "--detach", "--wait", "--wait-timeout", "35",
                                           "--no-deps", "--no-build", "--pull", "never",
                                           "--scale", f"{service}={len(ids)}", service])
        except DockerError:
            command_ok = False
        emit(phase="verify")
        try:
            after = compose._service_records()
            after_ids = set(after.get(service, {}))
            actual = _instances(compose, service, after_ids)
            same_unrelated = {name: records for name, records in after.items() if name != service} == unrelated
            mounts_preserved = (set(actual) == set(observed)
                                and all(observed[number]["mounts"] <= actual[number]["mounts"] for number in observed))
            exact_running = (len(actual) == len(observed)
                             and all(item["image"] == new_image_id and item["health"] in (None, "healthy")
                                     for item in actual.values()))
            if not (command_ok and same_unrelated and mounts_preserved and exact_running):
                return {**report, "outcome": "unconfirmed",
                        "reason": "readback_mismatch" if command_ok else "compose_command_unconfirmed",
                        "containers": sorted(after_ids), "unrelated_services_unchanged": same_unrelated,
                        "mounts_preserved": mounts_preserved, "requested_image_running": exact_running}
            return {**report, "outcome": "applied", "containers": sorted(after_ids),
                    "unrelated_services_unchanged": True, "mounts_preserved": True}
        except DockerError:
            return {**report, "outcome": "unconfirmed",
                    "reason": "readback_unavailable" if command_ok else "compose_command_unconfirmed"}
