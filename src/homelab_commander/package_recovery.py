"""Diagnose and roll back Thelyn packages independently of the live MCP."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from .package_cli import PackageError, Packages

_PROTOCOL = "2025-06-18"
_CLIENT = {"name": "commander-recovery", "version": "1"}
_PROBE = "".join(
    json.dumps({"jsonrpc": "2.0", **frame}) + "\n"
    for frame in (
        {"id": 1, "method": "initialize",
         "params": {"protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": _CLIENT}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
    )
)
_PROBE_LABEL = "io.homelab.commander.recovery"


class Recovery:
    """Use the package lock and select only a locally proven Thelyn MCP image."""

    def __init__(self, packages: Packages, *, run=subprocess.run, timeout=15):
        self.packages = packages
        self.run = run
        self.timeout = timeout

    def _invoke(self, *args, timeout=None, **options):
        return self.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, errors="replace", timeout=timeout or self.timeout, check=False,
                        **options)

    def _cleanup(self, label):
        """Remove only a timed-out probe whose unique label matches this invocation."""
        try:
            result = self._invoke("container", "ls", "-aq", "--filter", f"label={label}", timeout=5)
            ids = result.stdout.split()
            if result.returncode or len(ids) > 1:
                return False
            if not ids:
                return True
            if not re.fullmatch(r"[a-f0-9]{12,64}", ids[0]):
                return False
            return self._invoke("container", "rm", "-f", ids[0], timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _probe(self, image_id):
        if image_id is None:
            return "unpinned"
        try:
            seen = self._invoke("image", "inspect", "--format", "{{.Id}}", image_id)
            if seen.returncode or seen.stdout.strip() != image_id:
                return "image-unavailable"
            files = [part for path in self.packages.compose for part in ("-f", str(path))]
            env = {**os.environ, "COMMANDER_MCP_IMAGE": image_id}
            config = self._invoke("compose", *files, "config", "--format", "json", env=env)
            if config.returncode:
                return "invalid-compose"
            try:
                service = json.loads(config.stdout)["services"]["mcp"]
                if service.get("build") is not None:
                    return "compose-not-image-only"
                if service["image"] != image_id:
                    return "compose-image-mismatch"
            except (AttributeError, ValueError, KeyError, TypeError):
                return "invalid-compose"

            nonce = uuid4().hex
            label = f"{_PROBE_LABEL}={nonce}"
            try:
                reply = self._invoke("compose", *files, "run", "--rm", "-T", "--no-deps",
                                     "--pull", "never", "--name", f"commander-recovery-{nonce}",
                                     "--label", label, "mcp", input=_PROBE, env=env)
            except subprocess.TimeoutExpired:
                return "mcp-timeout" if self._cleanup(label) else "probe-cleanup-unverified"
            if reply.returncode:
                return "mcp-process-failed"
        except (OSError, subprocess.SubprocessError):
            return "docker-unavailable"

        try:
            replies = [json.loads(line) for line in reply.stdout.splitlines()]
            init, listing = replies
            if (init["jsonrpc"] == listing["jsonrpc"] == "2.0" and
                    type(init["id"]) is int and init["id"] == 1 and
                    type(listing["id"]) is int and listing["id"] == 2 and
                    "error" not in init and "error" not in listing and
                    init["result"]["protocolVersion"] == _PROTOCOL and
                    init["result"]["serverInfo"]["name"] == "homelab-commander" and
                    isinstance(listing["result"]["tools"], list)):
                return "healthy"
        except (ValueError, KeyError, TypeError):
            pass
        return "mcp-protocol-failed"

    def run_check(self, *, repair=False):
        status = {"component": "mcp", "changed": False}
        with self.packages._locked():
            state = self.packages._read()
            selection = state.get("mcp")
            if selection is None:
                return {**status, "status": "not-installed"}

            current, previous = selection.get("current_id"), selection.get("previous_id")
            status.update(current_id=current, previous_id=previous)
            try:
                if self._invoke("info", "--format", "{{.ServerVersion}}", timeout=5).returncode:
                    return {**status, "status": "docker-unavailable"}
            except (OSError, subprocess.SubprocessError):
                return {**status, "status": "docker-unavailable"}

            diagnosis = self._probe(current)
            status["diagnosis"] = diagnosis
            if diagnosis == "healthy":
                return {**status, "status": "healthy"}
            if not repair:
                return {**status, "status": "unhealthy"}
            if diagnosis not in {"image-unavailable", "mcp-timeout", "mcp-process-failed", "mcp-protocol-failed"}:
                return {**status, "status": "repair-not-safe"}
            if not previous or previous == current or not selection["previous"]:
                return {**status, "status": "no-recorded-rollback"}

            fallback = self._probe(previous)
            if fallback != "healthy":
                return {**status, "status": "rollback-unavailable", "fallback": fallback}

            # Do not make the just-failed image the next rollback candidate.
            state["mcp"] = {"current": selection["previous"], "current_id": previous,
                            "previous": None, "previous_id": None}
            self.packages._write(state)
            return {**status, "status": "rolled-back", "changed": True, "selected_id": previous}


def main(argv=None):
    cli = argparse.ArgumentParser(prog="commander-recovery")
    cli.add_argument("--state", required=True, type=Path, help="existing commander-package selection")
    cli.add_argument("--compose", required=True, type=Path, action="append",
                     help="same Compose files and ordering as commander-package")
    cli.add_argument("action", choices=("diagnose", "repair"))
    args = cli.parse_args(argv)
    try:
        result = Recovery(Packages(args.state, args.compose)).run_check(repair=args.action == "repair")
    except (OSError, ValueError, PackageError):
        result = {"component": "mcp", "status": "package-state-unavailable", "changed": False}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"healthy", "rolled-back"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
