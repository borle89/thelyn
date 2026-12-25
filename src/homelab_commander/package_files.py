"""List and verify module files owned by an installed Thelyn package."""
from __future__ import annotations

import base64
import hashlib
from importlib import metadata
from pathlib import PurePosixPath


def inventory() -> dict:
    try:
        dist = metadata.distribution("homelab-commander")
    except metadata.PackageNotFoundError:
        return {"source": "not-installed", "files": []}

    package_root = dist.locate_file("homelab_commander").resolve()
    entries = []
    for entry in dist.files or ():
        rel = PurePosixPath(str(entry))
        if (len(rel.parts) != 2 or rel.parts[0] != "homelab_commander" or rel.suffix != ".py"
                or rel.name in (".", "..") or entry.hash is None or entry.hash.mode != "sha256"):
            continue
        path = dist.locate_file(entry)
        record = {"path": rel.as_posix(), "sha256_record": entry.hash.value, "state": "unavailable"}
        try:
            if (not path.is_symlink() and path.resolve(strict=True).parent == package_root
                    and path.is_file()):
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").digest()
                encoded = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
                record["state"] = "matches" if encoded == entry.hash.value else "changed"
        except OSError:
            pass
        entries.append(record)
    return {"source": "wheel-record" if entries else "no-package-file-list",
            "files": sorted(entries, key=lambda row: row["path"])}
