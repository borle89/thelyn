"""Exact-container Docker registry discovery, without pulling or changing images."""
import http.client
import json
import re
from urllib.parse import quote

from .compose import PROJECT, SERVICE, ONEOFF, PROJECT_NAME, SERVICE_NAME
from .docker import DockerError, FULL_ID, MAX_BODY
from .docker_images import inspect_image, reference_for, _registry_header

DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def _identity(labels):
    if not isinstance(labels, dict):
        labels = {}
    project, service = labels.get(PROJECT), labels.get(SERVICE)
    if (isinstance(project, str) and PROJECT_NAME.fullmatch(project)
            and isinstance(service, str) and SERVICE_NAME.fullmatch(service)):
        return {"kind": "compose_service" if labels.get(ONEOFF) in ("False", "false") else "compose_oneoff",
                "project": project, "service": service}
    return {"kind": "standalone", "project": None, "service": None}


def inventory(docker):
    rows = docker._request("GET", "/containers/json?all=1", (200,))
    if not isinstance(rows, list):
        raise DockerError("Invalid Docker container list")
    return {"items": [{**docker._summary(row), **_identity(row.get("Labels"))}
                      for row in rows]}


def _reference(value):
    # Docker uses :latest when the final component has neither tag nor digest.
    if not isinstance(value, str) or not value or DIGEST.fullmatch(value):
        raise DockerError("Container image has no resolvable registry reference")
    if "@" not in value and ":" not in value.rsplit("/", 1)[-1]:
        value += ":latest"
    return reference_for(value)


def registry_descriptor(docker, reference):
    """Use the configured Engine's distribution API and exact registry auth."""
    canonical, _ = reference_for(reference)
    registry = canonical.split("/", 1)[0]
    auth = _registry_header(registry)
    headers = {"Accept": "application/json"}
    if auth is not None:
        headers["X-Registry-Auth"] = auth
    conn = docker.connection(5)
    try:
        conn.request("GET", "/distribution/" + quote(canonical, safe="/:@") + "/json", headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise DockerError("Registry metadata unavailable")
            raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise DockerError("Registry metadata response too large")
        data = json.loads(raw)
        desc = data.get("Descriptor") if isinstance(data, dict) else None
        digest = desc.get("digest") if isinstance(desc, dict) else None
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise DockerError("Registry digest not confirmed")
        return {"digest": digest, "media_type": desc.get("mediaType"),
                "platforms": data.get("Platforms", [])}
    except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
        raise DockerError("Registry metadata unavailable") from None
    finally:
        conn.close()


_SINGLE_MANIFEST = {"application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.v2+json"}


def _exact_platform(descriptor):
    if descriptor.get("media_type") not in _SINGLE_MANIFEST:
        return None
    platforms = descriptor.get("platforms")
    if not isinstance(platforms,list) or len(platforms) != 1 or not isinstance(platforms[0],dict):
        return None
    row = platforms[0]
    os_name, arch, variant = row.get("os"),row.get("architecture"),row.get("variant","")
    if not all(isinstance(v,str) and v for v in (os_name,arch)) or not isinstance(variant,str):
        return None
    return os_name,arch,variant


def _confirmed_candidate(docker, repo, installed, image, remote):
    # A manifest index cannot directly be compared to one local platform
    # manifest. Require both exact single manifests and matching platform.
    if len(installed) != 1:
        return None
    platform = _exact_platform(remote)
    if platform is None:
        return None
    local = (image.get("Os"),image.get("Architecture"),image.get("Variant",""))
    if platform != local:
        return None
    old = installed[0]
    try:
        prior = registry_descriptor(docker, repo + "@" + old)
    except DockerError:
        return None
    if prior.get("digest") != old or _exact_platform(prior) != platform:
        return None
    return {"old_digest":old,"candidate_digest":remote["digest"],
            "platform":"/".join(value for value in platform if value)}


def check_container(docker, container_id):
    """Compare a running/deployed image's repository digest with its current tag."""
    if not isinstance(container_id, str) or not FULL_ID.fullmatch(container_id):
        raise DockerError("Select the full Docker container ID")
    view, raw = docker._inspect(container_id)
    if view["id"] != container_id:
        raise DockerError("Docker container identity changed")
    config = raw.get("Config")
    if not isinstance(config, dict):
        raise DockerError("Docker image configuration unavailable")
    image_id = raw.get("Image")
    report = {"container_id": container_id, "names": view["names"], "state": view["state"],
              **_identity(config.get("Labels")), "reference": None, "installed_image_id": image_id,
              "installed_digests": [], "registry_digest": None, "registry_media_type": None,
              "status": "unsupported", "apply_supported": False}
    try:
        canonical, pinned = _reference(config.get("Image"))
    except DockerError:
        return report
    report["reference"] = canonical
    if pinned:
        report["status"] = "pinned"
        return report
    repo = canonical.rsplit(":", 1)[0]
    try:
        image = inspect_image(docker, image_id)
    except DockerError:
        report["status"] = "unavailable"
        return report
    for digest in image.get("RepoDigests") or []:
        try:
            local, is_digest = reference_for(digest)
        except DockerError:
            continue
        if is_digest and local.rsplit("@", 1)[0] == repo:
            report["installed_digests"].append(local.rsplit("@", 1)[1])
    report["installed_digests"] = sorted(set(report["installed_digests"]))
    try:
        remote = registry_descriptor(docker, canonical)
    except DockerError:
        report["status"] = "unavailable"
        return report
    report["registry_digest"] = remote["digest"]
    report["registry_media_type"] = remote["media_type"]
    if not report["installed_digests"]:
        report["status"] = "local_digest_unknown"
    elif remote["digest"] in report["installed_digests"]:
        report["status"] = "same_digest"
    else:
        # A local platform manifest can differ from a registry manifest index;
        # this is evidence of a difference, not a promise of an available update.
        report["status"] = "digest_differs"
        confirmed = _confirmed_candidate(docker, repo, report["installed_digests"], image, remote)
        if confirmed is not None:
            report["confirmed_candidate"] = confirmed
    return report
