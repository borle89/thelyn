"""Install metadata for files owned by an exact Go Agent release."""
import hashlib
from pathlib import Path
import re

VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?")
PLATFORM = re.compile(r"linux-(?:amd64|arm64)")
DIGEST = re.compile(r"[a-f0-9]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def shape(inventory, *, version, platform, owned_paths):
    if (set(inventory) != {"schema_version", "version", "platform", "files"}
            or type(inventory["schema_version"]) is not int or inventory["schema_version"] != 1
            or inventory["version"] != version or len(version) > 64 or not VERSION.fullmatch(version)
            or inventory["platform"] != platform or not PLATFORM.fullmatch(platform)
            or not isinstance(inventory["files"], list) or not inventory["files"]):
        raise ValueError("invalid agent release inventory")
    result = {}
    for entry in inventory["files"]:
        if (not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
                or not isinstance(entry["path"], str) or not NAME.fullmatch(entry["path"])
                or entry["path"] not in owned_paths or entry["path"] in result
                or not isinstance(entry["sha256"], str) or not DIGEST.fullmatch(entry["sha256"])):
            raise ValueError("invalid path or checksum in agent release inventory")
        result[entry["path"]] = entry["sha256"]
    return result


def verify_release(inventory, *, version, platform, owned_paths, staged_files):
    """Check selected staged bytes against their own release, never previous bytes."""
    expected = shape(inventory, version=version, platform=platform, owned_paths=owned_paths)
    if set(expected) != set(staged_files):
        raise ValueError("staged files do not match selected agent inventory")
    for path, digest in expected.items():
        local = Path(staged_files[path])
        if local.is_symlink() or not local.is_file():
            raise ValueError("expected staged regular agent file")
        with local.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("staged file checksum does not match selected release")
