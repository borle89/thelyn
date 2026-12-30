"""Public GitHub release assets use the existing digest-pinned Agent cache."""
from hashlib import sha256
import json
import re
from urllib.parse import quote
from urllib.request import Request, build_opener

from .agent_artifacts import ArtifactRef, ArtifactUnavailable, _ReleaseRedirect
from .release_check import version_key
from .release_channels import choose_public
from .agent_release_naming import AGENT_RUNTIME_NAME, select_agent_asset


def public_release_source(repository, *, opener=None):
    """The distribution-owned repository, not a configurable or private URL."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid public release repository")
    api = "https://api.github.com/repos/" + repository + "/releases"
    opener = opener or build_opener(_ReleaseRedirect()).open
    agent_platforms = ("linux-amd64", "linux-arm64")

    def get_json(url):
        request = Request(url, headers={"Accept":"application/vnd.github+json", "User-Agent":"Thelyn release check"})
        with opener(request, timeout=8) as response:
            payload = response.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            raise ValueError("release metadata too large")
        return json.loads(payload)

    def release(version):
        if version_key(version) is None:
            raise ArtifactUnavailable("invalid Agent release version")
        tag = "host-agent-" + version
        try:
            row = get_json(api + "/tags/" + quote(tag, safe=""))
            if row["tag_name"] != tag or row["draft"] is not False:
                raise ValueError("public release not published")
            if not isinstance(row["assets"], list) or len(row["assets"]) > 100:
                raise ValueError("invalid asset list")
            return row
        except (OSError, KeyError, TypeError, ValueError):
            raise ArtifactUnavailable("public Agent release metadata unavailable") from None

    def asset(row, version, platform, name):
        try:
            matches = [item for item in row["assets"] if item.get("name") == name and item.get("state") == "uploaded"]
            if len(matches) != 1:
                raise ValueError("asset unavailable")
            item = matches[0]
            digest = item["digest"]
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise ValueError("public release digest unavailable")
            expected_url = "https://github.com/" + repository + "/releases/download/" + row["tag_name"] + "/" + name
            if item["browser_download_url"] != expected_url:
                raise ValueError("unexpected public asset origin")
            return ArtifactRef(version, platform, expected_url, digest[7:], size_bytes=item["size"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ArtifactUnavailable("public Agent release asset not confirmed") from None

    def select_asset(row, platform, updater=False):
        try:
            return select_agent_asset({item["name"] for item in row["assets"]
                                       if item.get("state") == "uploaded"}, platform, updater)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ArtifactUnavailable("public Agent release asset not confirmed") from None

    def resolve(version, platform):
        machine = platform.removesuffix("-updater")
        if machine not in agent_platforms or platform not in (machine, machine + "-updater"):
            raise ArtifactUnavailable("invalid Agent platform")
        row = release(version)
        name = select_asset(row, machine, platform.endswith("-updater"))
        return asset(row, version, platform, name)

    def catalog():
        from .release_check import fetch_releases
        return fetch_releases(api, opener=opener)

    def latest_installation(channel):
        selected = choose_public(catalog(), "agent", None, channel=channel)["latest"]
        if selected is None:
            raise ArtifactUnavailable("no published Agent release in selected channel")
        version = selected["version"]
        row = release(version)
        bundles = {}
        for platform in agent_platforms:
            agent = asset(row, version, platform, select_asset(row, platform))
            updater = asset(row, version, platform + "-updater", select_asset(row, platform, True))
            inventory = asset(row, version, platform, "owned-files-" + platform + ".json")
            try:
                if inventory.size_bytes is None or inventory.size_bytes > 65536:
                    raise ValueError("invalid inventory size")
                with opener(Request(inventory.release_url), timeout=8) as response:
                    raw = response.read(65537)
                if len(raw) != inventory.size_bytes or sha256(raw).hexdigest() != inventory.sha256:
                    raise ValueError("inventory digest mismatch")
                value = json.loads(raw)
                if value != {"schema_version":1,"version":version,"platform":platform,
                             "files":[{"path":AGENT_RUNTIME_NAME,"sha256":agent.sha256}]}:
                    raise ValueError("inventory does not match package")
            except (OSError, ValueError, TypeError):
                raise ArtifactUnavailable("public Agent inventory unavailable") from None
            bundles[platform] = (agent, updater, value)
        return bundles

    resolve.release_catalog = catalog
    resolve.latest_installation = latest_installation
    return resolve
