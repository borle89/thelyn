"""Pull one selected Docker image and verify its local identity."""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
from urllib.parse import quote, urlencode

from .credentials import resolve_token
from .docker import DockerError, MAX_BODY, _unique_pairs
from .proxmox import ProxmoxError

_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_HOST = r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?"
_TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_REF = re.compile(rf"(?P<name>(?:{_HOST}/)?{_COMPONENT}(?:/{_COMPONENT})*)(?:@(?P<digest>sha256:[a-f0-9]{{64}})|:(?P<tag>{_TAG}))\Z")
_ID = re.compile(r"sha256:[a-f0-9]{64}\Z")


def reference_for(reference):
    if not isinstance(reference, str):
        raise DockerError("Use an image reference with a tag or digest")
    match = _REF.fullmatch(reference)
    if not match:
        raise DockerError("Use an image reference with a tag or digest")
    name = match["name"]
    first, sep, remainder = name.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        host, path = first, remainder
    else:
        host, path = "docker.io", name
    if host in {"index.docker.io", "registry-1.docker.io"}:
        host = "docker.io"
    if host == "docker.io" and "/" not in path:
        path = "library/" + path
    separator, value = ("@", match["digest"]) if match["digest"] else (":", match["tag"])
    return f"{host}/{path}{separator}{value}", bool(match["digest"])


def _registry_header(host):
    """Use only the operator's credential reference for the exact registry."""
    config = os.environ.get("HOMELAB_COMMANDER_DOCKER_REGISTRIES_CONFIG")
    if not config:
        return None
    try:
        with open(config, encoding="utf-8") as stream:
            registries = json.loads(stream.read(MAX_BODY + 1), object_pairs_hook=_unique_pairs)
        if not isinstance(registries, dict):
            raise ValueError
        if host not in registries:
            return None
        entry = registries[host]
        if (not isinstance(entry, dict) or set(entry) != {"username", "credential_ref"}
                or any(not isinstance(value, str) or not value.strip() for value in entry.values())):
            raise ValueError
        token = resolve_token(entry["credential_ref"])
    except (OSError, ValueError, RecursionError, ProxmoxError):
        raise DockerError("Docker registry authentication configuration unavailable or invalid") from None
    payload = {"username": entry["username"], "password": token,
               "serveraddress": "https://index.docker.io/v1/" if host == "docker.io" else host}
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode("ascii")


class DownloadProgress:
    """Aggregate only Docker-reported layer byte counts, never extraction bytes."""
    def __init__(self):
        self.layers = {}

    def record(self, record):
        from .web_progress import emit
        layer, status = record.get("id"), record.get("status")
        if not isinstance(layer,str) or not layer or not isinstance(status,str):
            return
        if status in {"Pulling fs layer", "Waiting", "Downloading", "Download complete", "Already exists", "Pull complete", "Extracting", "Verifying Checksum"}:
            previous = self.layers.get(layer, (0,None,False))
            have,total,cached = previous
            if status == "Already exists":
                have,total,cached = 0,0,True
            elif status == "Downloading":
                detail = record.get("progressDetail")
                if isinstance(detail,dict):
                    a,b = detail.get("current"),detail.get("total")
                    if type(a) is int and type(b) is int and 0<=a<=b and b>0:
                        have,total = max(have,a),b
            elif status in {"Download complete","Pull complete","Extracting"} and total is not None:
                have=total
            self.layers[layer]=(have,total,cached)
            have=sum(v[0] for v in self.layers.values())
            totals=[v[1] for v in self.layers.values()]
            total=sum(totals) if all(v is not None for v in totals) else None
            emit(phase="download",bytes=have,total=total if total else None)


def _pull_stream(client, query, auth=None):
    from .web_progress import emit
    tracker = DownloadProgress()
    emit(phase="download")
    conn = client.connection(30)
    try:
        route = "/images/create?" + urlencode(query)
        if auth is None:
            conn.request("POST", route)
        else:
            conn.request("POST", route, headers={"X-Registry-Auth": auth})
        with conn.getresponse() as response:
            if response.status != 200:
                raise DockerError(f"Docker image pull returned HTTP {response.status}")
            pending = b""
            observed = False
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                pending += chunk
                lines = pending.split(b"\n")
                pending = lines.pop()
                if len(pending) > MAX_BODY:
                    raise DockerError("Docker image progress record too large")
                for line in lines:
                    observed = _progress(line, tracker) or observed
            observed = _progress(pending, tracker) or observed
            if not observed:
                raise DockerError("Docker returned no image pull confirmation")
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        raise DockerError("Docker image pull not confirmed; inspect local image before retrying") from None
    finally:
        conn.close()


def _progress(line, tracker=None):
    if not line.strip():
        return False
    record = json.loads(line)
    if not isinstance(record, dict):
        raise DockerError("Invalid Docker image pull response")
    if "error" in record or "errorDetail" in record:
        raise DockerError("Docker reported an image pull error")
    if tracker is not None:
        tracker.record(record)
    return True


def pull_image(client, reference):
    expected, digest = reference_for(reference)
    if digest:
        query = {"fromImage": expected}
    else:
        repository, tag = expected.rsplit(":", 1)
        query = {"fromImage": repository, "tag": tag}
    _pull_stream(client, query, _registry_header(expected.split('/', 1)[0]))
    result = client._request("GET", "/images/" + quote(expected, safe="/:@") + "/json", (200,))
    actual_id = result.get("Id") if isinstance(result, dict) else None
    names = result.get("RepoDigests" if digest else "RepoTags") if isinstance(result, dict) else None
    if (not isinstance(actual_id, str) or not _ID.fullmatch(actual_id) or not isinstance(names, list)
            or not any(isinstance(name, str) and _REF.fullmatch(name) and reference_for(name)[0] == expected
                       for name in names)):
        raise DockerError("Local image identity could not be verified")
    return {"reference": expected, "image_id": actual_id}


def engine_info(client):
    """Return bounded diagnostics, not the Engine's complete host configuration."""
    version = client._request("GET", "/version", (200,))
    info = client._request("GET", "/info", (200,))
    if not isinstance(version, dict) or not isinstance(info, dict):
        raise DockerError("Invalid Docker Engine metadata")
    return {"version": {key: version.get(key) for key in ("Version", "ApiVersion", "Os", "Arch")},
            "usage": {key: info.get(key) for key in ("Containers", "ContainersRunning",
                                   "ContainersPaused", "ContainersStopped", "Images", "Driver")}}


def inspect_image(client, image_id):
    if not isinstance(image_id, str) or not _ID.fullmatch(image_id):
        raise DockerError("Select the full Docker image ID")
    row = client._request("GET", f"/images/{image_id}/json", (200,))
    if not isinstance(row, dict) or row.get("Id") != image_id:
        raise DockerError("Docker image identity mismatch")
    return {key: row.get(key) for key in ("Id", "RepoTags", "RepoDigests", "Created", "Size",
                                         "Architecture", "Os")}


def tag_image(client, image_id, reference):
    inspect_image(client, image_id)
    canonical, digest = reference_for(reference)
    if digest:
        raise DockerError("An image tag, not a digest, is required")
    repo, tag = canonical.rsplit(":", 1)
    query = urlencode({"repo": repo, "tag": tag})
    client._request("POST", f"/images/{image_id}/tag?{query}", (201,), decode=False)
    saved = client._request("GET", f"/images/{quote(canonical, safe='')}/json", (200,))
    if not isinstance(saved, dict) or saved.get("Id") != image_id:
        raise DockerError("Docker image tag not confirmed")
    return {"id": image_id, "reference": canonical, "verified": True}


def remove_image(client, image_id):
    inspect_image(client, image_id)
    client._request("DELETE", f"/images/{image_id}?force=false&noprune=true", (200,), decode=False)
    rows = client._request("GET", "/images/json?all=true", (200,))
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("Id"), str)
                                             for row in rows) or any(row["Id"] == image_id for row in rows):
        raise DockerError("Docker image removal not confirmed; inspect before retrying")
    return {"id": image_id, "removed": True}


def remove_network(client, network_id):
    from .docker import FULL_ID

    if not isinstance(network_id, str) or not FULL_ID.fullmatch(network_id):
        raise DockerError("Select the full Docker network ID")
    row = client.inspect_network(network_id)
    if row["id"] != network_id or row["container_ids"]:
        raise DockerError("Docker network identity changed or containers are attached")
    client._request("DELETE", f"/networks/{network_id}", (204,), decode=False)
    if any(row["Id"] == network_id for row in client.networks()):
        raise DockerError("Docker network removal not confirmed; inspect before retrying")
    return {"id": network_id, "removed": True}


def remove_volume(client, name):
    row = client.inspect_volume(name)
    if row["container_ids"]:
        raise DockerError("Docker volume is attached to a container")
    client._request("DELETE", f"/volumes/{name}?force=false", (204,), decode=False)
    if any(row["Name"] == name for row in client.volumes()):
        raise DockerError("Docker volume removal not confirmed; inspect before retrying")
    return {"name": name, "removed": True}
