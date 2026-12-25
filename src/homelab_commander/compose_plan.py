"""Plan a bounded comparison of one rendered Compose service and deployed replicas."""
from __future__ import annotations

import json
import os
import stat

from .compose import Compose, SERVICE_NAME
from .docker import DockerError, MAX_BODY, _absolute_path
from .targets import current_target

ENV = "HOMELAB_COMMANDER_COMPOSE_RENDERED"


def _read_projection():
    target = current_target("docker")
    path = target.get("compose_rendered") if target is not None else os.environ.get(ENV)
    if not _absolute_path(path):
        raise DockerError("Configure an absolute rendered Compose JSON path")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > MAX_BODY:
                raise DockerError("Invalid rendered Compose file")
            raw = stream.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise DockerError("Rendered Compose file too large")
        return json.loads(raw)
    except (OSError, ValueError, RecursionError):
        raise DockerError("Rendered Compose file unavailable or invalid") from None


def service_config_plan(compose: Compose, service: str):
    """Compare image reference and replica count, never applying the plan."""
    if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service):
        raise DockerError("Invalid Compose service name")
    desired = _read_projection()
    if not isinstance(desired, dict) or desired.get("name") != compose.project:
        raise DockerError("Rendered Compose project does not match configured project")
    services = desired.get("services")
    config = services.get(service) if isinstance(services, dict) else None
    if not isinstance(config, dict):
        raise DockerError("Rendered Compose service not found")
    image = config.get("image")
    if not isinstance(image, str) or not image or len(image) > 1024:
        raise DockerError("Rendered Compose service has no image reference")
    deployment = config.get("deploy", {})
    if not isinstance(deployment, dict):
        raise DockerError("Invalid rendered Compose deploy settings")
    scale, replicas = config.get("scale"), deployment.get("replicas")
    if (any(value is not None and (type(value) is not int or value < 0)
            for value in (scale, replicas)) or (scale is not None and replicas is not None and scale != replicas)):
        raise DockerError("Invalid or conflicting rendered Compose replica settings")
    wanted = scale if scale is not None else replicas if replicas is not None else 1

    ids = compose._inventory().get(service)
    if not ids:
        raise DockerError("No deployed containers for that Compose service")
    instances = []
    for cid in sorted(ids):
        view, raw = compose.docker._inspect(cid)
        stored = raw.get("Config")
        deployed_image = stored.get("Image") if isinstance(stored, dict) else None
        if view["id"] != cid or not isinstance(deployed_image, str) or not deployed_image:
            raise DockerError("Deployed Compose replica identity or image unavailable")
        instances.append({"id": cid, "image_reference_matches": deployed_image == image})
    if compose._inventory().get(service) != ids:
        raise DockerError("Compose membership changed during planning")

    return {"service": service, "observed_replicas": len(ids), "desired_replicas": wanted,
            "replica_count_matches": len(ids) == wanted, "containers": instances,
            "compared_fields": ["image_reference", "replica_count"]}
