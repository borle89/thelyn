#!/usr/bin/env python3
"""Stage versioned, installer-consumable Linux Go agent binaries (never publish)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

from agent_release_inventory import verify_release

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
MACHINES = {"amd64": 62, "arm64": 183}
ASSET_PREFIX = "rootine-host-agent-linux-"
UPDATER_PREFIX = "rootine-agent-updater-linux-"


def staged_asset(path, arch):
    with path.open("rb") as stream:
        header = stream.read(20)
        if (len(header) != 20 or header[:6] != b"\x7fELF\x02\x01"
                or int.from_bytes(header[18:20], "little") != MACHINES[arch]):
            raise ValueError(f"{path.name} did not build as Linux {arch}")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"platform": f"linux-{arch}", "asset": path.name, "sha256": digest,
            "size_bytes": path.stat().st_size}


def stage(version, destination, go, *, updater_package="./cmd/rootine-agent-updater"):
    if len(version) > 63 or not VERSION.fullmatch(version):
        raise ValueError("version must be an exact vMAJOR.MINOR.PATCH or prerelease tag")
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(destination)
    go = shutil.which(go)
    if not go:
        raise ValueError("Go executable not found")
    env = dict(os.environ, GOTOOLCHAIN="local", GOWORK="off", GOFLAGS="")
    go_version = subprocess.check_output([go, "version"], env=env, text=True).split()[2]
    machine = platform.machine().lower()
    native_arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
    if platform.system() != "Linux":
        native_arch = None
    with tempfile.TemporaryDirectory(prefix=".rootine-agent-release-", dir=destination.parent) as temp:
        output = Path(temp) / "assets"
        output.mkdir()
        def build(component, package):
            entries = []
            for arch in MACHINES:
                binary = output / (component + arch)
                flags = [go, "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
                         "-ldflags", f"-buildid= -X main.agentVersion={version}", "-o", str(binary), package]
                subprocess.run(flags, cwd=ROOT / "hostagent",
                               env=dict(env, GOOS="linux", GOARCH=arch, GOAMD64="v1",
                                        GOARM64="v8.0", CGO_ENABLED="0"), check=True)
                binary.chmod(0o755)
                entry = staged_asset(binary, arch)
                if arch == native_arch:
                    actual = subprocess.check_output([binary, "--version"], env=env, text=True).strip()
                    if actual != version:
                        raise ValueError(f"{binary.name} did not report requested version")
                    entry["verification"] = "executed_version"
                else:
                    entry["verification"] = "build_only"
                entries.append(entry)
            return entries

        assets = build(ASSET_PREFIX, ".")
        updater = build(UPDATER_PREFIX, updater_package) if updater_package else []
        sums = []
        for e in assets:
            inventory = {
                "schema_version": 1, "version": version, "platform": e["platform"],
                "files": [{"path": "rootine-host-agent", "sha256": e["sha256"]}],
            }
            verify_release(inventory, version=version, platform=e["platform"], owned_paths={"rootine-host-agent"},
                           staged_files={"rootine-host-agent": output / e["asset"]})
            inventory_name = f"owned-files-{e['platform']}.json"
            encoded = (json.dumps(inventory, indent=2) + "\n").encode()
            (output / inventory_name).write_bytes(encoded)
            e["owned_inventory"] = inventory_name
            sums.append(f"{hashlib.sha256(encoded).hexdigest()}  {inventory_name}\n")
        sums.extend(f"{e['sha256']}  {e['asset']}\n" for e in assets + updater)
        (output / "SHA256SUMS").write_text("".join(sums), encoding="ascii")
        manifest = {"schema_version": 1, "component": "rootine-host-agent", "version": version,
                    "release_tag": f"host-agent-{version}", "go_toolchain": go_version, "artifacts": assets}
        if updater:
            manifest["updaters"] = updater
            workers = {e["platform"]: e for e in updater}
            manifest["install_pairs"] = [
                {"platform": e["platform"], "owned_inventory": e["owned_inventory"],
                 "agent": {"asset": e["asset"], "sha256": e["sha256"]},
                 "updater": {"asset": workers[e["platform"]]["asset"], "sha256": workers[e["platform"]]["sha256"]}}
                for e in assets
            ]
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        # Never replace another release directory.
        destination.mkdir()
        try:
            for path in output.iterdir():
                os.replace(path, destination / path.name)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="exact agent release tag")
    parser.add_argument("--output", required=True, type=Path, help="new directory under an existing parent")
    parser.add_argument("--go", default="go")
    parser.add_argument("--updater-package", default="./cmd/rootine-agent-updater",
                        help="local Go package for the separate supervisor binary")
    args = parser.parse_args()
    try:
        print(stage(args.version, args.output, args.go, updater_package=args.updater_package))
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        parser.exit(1, f"Agent release staging failed: {err}\n")


if __name__ == "__main__":
    main()
