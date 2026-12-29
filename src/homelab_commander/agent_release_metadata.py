"""Connected release metadata validation, without network or credentials."""
import re
from .agent_artifacts import ArtifactUnavailable

_DIGEST_LINE = re.compile(r"([0-9a-f]{64}) [ *]([A-Za-z0-9_.-]+)")

def verified_asset_digest(manifest, sums, *, version, tag, machine, updater, asset, candidates):
    """Match manifest and checksum list against the selected published asset."""
    if manifest["version"] != version or manifest["release_tag"] != tag:
        raise ArtifactUnavailable("connected agent release version not confirmed")
    entries = manifest["updaters" if updater else "artifacts"]
    matching = [item for item in entries if item["platform"] == machine and item["asset"] == asset]
    if len(matching) != 1 or matching[0]["size_bytes"] != candidates[asset]["size"]:
        raise ArtifactUnavailable("connected agent release asset not confirmed")
    expected = matching[0]["sha256"]
    digests = [found[1] for line in sums.splitlines()
               if (found := _DIGEST_LINE.fullmatch(line)) and found[2] == asset]
    if digests != [expected]:
        raise ArtifactUnavailable("connected agent release checksum not confirmed")
    return expected
