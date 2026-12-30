"""Resolve verified releases from an existing Thelyn repository connection."""
from functools import lru_cache
from hashlib import sha256
import json
from itertools import count
import re
from urllib.parse import quote, urlsplit

from . import gitea
from .agent_artifacts import ArtifactRef, ArtifactUnavailable, _private_release_response
from .release_check import normalize_releases, version_key
from .agent_release_metadata import _DIGEST_LINE, verified_asset_digest
from .agent_release_naming import AGENT_RUNTIME_NAME, agent_asset_names, select_agent_asset
from .targets import TargetConfigError, select_target, target_context


_VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?")
_PLATFORM = re.compile(r"(linux-(?:amd64|arm64))(-updater)?")
_METADATA_LIMIT = 65536


def connected_release_source(config, env):
    """Select an existing repo connection once; return a provider-neutral ref resolver."""
    if not isinstance(config, dict) or not {"repository"} <= config.keys() <= {"repository", "target"}:
        raise ValueError("invalid connected agent release source")
    try:
        target = select_target(gitea.configured_gitea_targets(env),
                               {"target": config["target"]} if "target" in config else {})
        repo = gitea._repo_path(config["repository"])
    except (gitea.GiteaError, TargetConfigError):
        raise ValueError("connected agent release source not configured") from None
    base = urlsplit(target["url"])
    origin = f"{base.scheme}://{base.netloc}"
    if base.scheme != "https":
        raise ValueError("connected agent release source requires HTTPS")

    def ref(version, platform, url, sha, size_bytes=None):
        try:
            return ArtifactRef(version, platform, url, sha,
                               credential_ref=target["credential_ref"], credential_origin=origin,
                               size_bytes=size_bytes)
        except (TypeError, ValueError):
            raise ArtifactUnavailable("invalid connected agent release asset reference") from None

    def metadata(version, platform, url):
        marker = ref(version, platform, url, "0" * 64)
        with _private_release_response(marker, timeout=30) as reply:
            data = reply.read(_METADATA_LIMIT + 1)
        if len(data) > _METADATA_LIMIT or not data:
            raise ArtifactUnavailable("invalid connected agent release metadata size")
        return data

    @lru_cache(maxsize=128)
    def resolve(version, platform):
        return _resolve_asset(version, platform, target=target, repo=repo, ref=ref, metadata=metadata)

    # Keep one cached resolver per connected target. Catalog listing and installation
    # selection share the same configured provider without duplicating transport.
    def release_rows():
        return _release_rows(target, repo)

    def release_catalog():
        return _release_catalog(release_rows)

    def latest_installation(preview=False):
        return _latest_installation(release_rows, target=target, repo=repo,
                                    metadata=metadata, resolve=resolve, preview=preview)

    resolve.latest_installation = latest_installation
    resolve.release_catalog = release_catalog
    return resolve


def _release_rows(target, repo):
    releases = []
    try:
        with target_context("gitea", target):
            seen_pages = set()
            for page in count(1):
                rows = gitea._get(f"{repo}/releases?limit=50&page={page}")
                if not isinstance(rows, list) or len(rows) > 50:
                    raise ValueError("invalid release page")
                if len(rows) == 50:
                    fingerprint = sha256(json.dumps(rows, sort_keys=True).encode()).digest()
                    if fingerprint in seen_pages:
                        raise ValueError("release catalog pagination repeated a page")
                    seen_pages.add(fingerprint)
                releases.extend(rows)
                if len(rows) < 50:
                    return releases
    except (gitea.GiteaError, TypeError, ValueError, AttributeError):
        raise ArtifactUnavailable("connected agent release listing unavailable") from None



def _release_catalog(release_rows):
    # Check only published metadata, without touching or downloading packages.
    entries = []
    try:
        for row in release_rows():
            tag = row.get("tag_name")
            if not isinstance(tag, str) or row.get("draft") is not False:
                continue
            if not tag.startswith("host-agent-"):
                # Core release tags share the same metadata listing; no image access.
                if tag.startswith("v") and version_key(tag) is not None:
                    entries.append(row)
                continue
            names = {asset["name"] for asset in row["assets"]
                     if type(asset.get("size")) is int and asset["size"] > 0}
            if {"manifest.json", "SHA256SUMS"} <= names:
                entries.append(row)
        return normalize_releases(entries)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ArtifactUnavailable("invalid connected agent release catalog") from None



def _latest_installation(release_rows, *, target, repo, metadata, resolve, preview=False):
    candidates = set()
    try:
        for row in release_rows():
            tag = row.get("tag_name")
            if not isinstance(tag, str) or not tag.startswith("host-agent-") or row.get("draft") is not False:
                continue
            version = tag.removeprefix("host-agent-")
            key = version_key(version)
            if key is not None and (preview or (key[3] and row.get("prerelease") is not True)):
                candidates.add(version)
    except (TypeError, ValueError, AttributeError):
        raise ArtifactUnavailable("connected agent release listing unavailable") from None

    for version in sorted(candidates, key=version_key, reverse=True):
        tag = "host-agent-" + version
        try:
            with target_context("gitea", target):
                release = gitea._get(f"{repo}/releases/tags/{quote(tag, safe='')}")
            if release["tag_name"] != tag or release["draft"] is not False:
                continue
            rows = release["assets"]
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("invalid installation asset listing")
            expected_names = {"manifest.json", "SHA256SUMS"}
            names = {item["name"] for item in rows}
            complete = True
            for platform in ("linux-amd64", "linux-arm64"):
                expected_names.add(f"owned-files-{platform}.json")
                for updater in (False, True):
                    matches = set(agent_asset_names(platform, updater)).intersection(names)
                    if len(matches) > 1:
                        raise ValueError("ambiguous agent installation assets")
                    if not matches:
                        complete = False
                    expected_names.update(matches)
            if not complete or not expected_names <= names:
                continue

            def unique_asset(name):
                items = [item for item in rows if item["name"] == name]
                if len(items) != 1 or type(items[0]["size"]) is not int or not 1 <= items[0]["size"] <= _METADATA_LIMIT:
                    raise ValueError("invalid installation metadata asset")
                return items[0]

            sums_ref = unique_asset("SHA256SUMS")
            sums = metadata(version, "linux-amd64", sums_ref["browser_download_url"]).decode("ascii")
            bundles = {}
            for platform in ("linux-amd64", "linux-arm64"):
                agent = resolve(version, platform)
                updater = resolve(version, platform + "-updater")
                inventory_name = f"owned-files-{platform}.json"
                inventory_ref = unique_asset(inventory_name)
                raw = metadata(version, platform, inventory_ref["browser_download_url"])
                matches = [found[1] for line in sums.splitlines()
                           if (found := _DIGEST_LINE.fullmatch(line)) and found[2] == inventory_name]
                if len(raw) != inventory_ref["size"] or matches != [sha256(raw).hexdigest()]:
                    raise ValueError("installation inventory checksum mismatch")
                inventory = json.loads(raw)
                if inventory != {"schema_version": 1, "version": version, "platform": platform,
                                 "files": [{"path": AGENT_RUNTIME_NAME, "sha256": agent.sha256}]}:
                    raise ValueError("installation inventory does not match the agent")
                bundles[platform] = (agent, updater, inventory)
            return bundles
        except (ArtifactUnavailable, gitea.GiteaError, KeyError, TypeError, ValueError, OSError):
            raise ArtifactUnavailable("connected agent installation release could not be verified") from None
    raise ArtifactUnavailable("no complete agent installation release in the selected channel")



def _resolve_asset(version, platform, *, target, repo, ref, metadata):
    """Resolve one exact artifact against its release metadata and configured origin."""
    match = _PLATFORM.fullmatch(platform)
    if not _VERSION.fullmatch(version) or not match:
        raise ArtifactUnavailable("invalid connected agent release version/platform")
    machine, updater = match.groups()
    tag = "host-agent-" + version
    try:
        with target_context("gitea", target):
            release = gitea._get(f"{repo}/releases/tags/{quote(tag, safe='')}")
        if release["tag_name"] != tag or release["draft"] is not False:
            raise ArtifactUnavailable("connected agent release tag not confirmed")
        rows = release["assets"]
        if not isinstance(rows, list) or len(rows) > 100:
            raise ArtifactUnavailable("invalid connected agent release asset list")
        asset = select_agent_asset({item["name"] for item in rows}, machine, bool(updater))
        candidates = {}
        for item in rows:
            name = item["name"]
            if name in {"manifest.json", "SHA256SUMS", asset}:
                if name in candidates:
                    raise ArtifactUnavailable("duplicate connected agent release asset")
                if type(item["size"]) is not int or item["size"] < 1:
                    raise ArtifactUnavailable("invalid connected agent release asset size")
                if name != asset and item["size"] > _METADATA_LIMIT:
                    raise ArtifactUnavailable("invalid connected agent release metadata size")
                # All credentialed URLs are validated against the configured connection origin.
                ref(version, platform, item["browser_download_url"], "0" * 64)
                candidates[name] = item
        manifest = json.loads(metadata(version, platform, candidates["manifest.json"]["browser_download_url"]))
        sums = metadata(version, platform, candidates["SHA256SUMS"]["browser_download_url"]).decode("ascii")
        expected = verified_asset_digest(manifest, sums, version=version, tag=tag,
            machine=machine, updater=updater, asset=asset, candidates=candidates)
        return ref(version, platform, candidates[asset]["browser_download_url"],
                   expected, candidates[asset]["size"])
    except (gitea.GiteaError, KeyError, TypeError, ValueError, OSError):
        raise ArtifactUnavailable("connected agent release metadata unavailable") from None
