"""Local Thelyn host operations; the invoking OS identity owns the permissions."""
from __future__ import annotations

import json
import re
import subprocess
import sys

_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,242}\.service")
_STATES = ("LoadState", "ActiveState", "SubState")
_LIMIT = 8192
_PROTOCOL_VERSION = 1
_AGENT_VERSION = "0.1.0"


class AgentError(RuntimeError):
    """Fixed error message for local agent responses."""


def _systemctl(*arguments: str) -> str:
    try:
        process = subprocess.run(
            ["systemctl", "--no-pager", *arguments],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise AgentError("systemd operation not confirmed") from None
    if process.returncode:
        raise AgentError("systemd rejected the operation")
    return process.stdout


def _status(unit: str) -> dict:
    response = _systemctl("show", *[f"--property={key}" for key in _STATES], "--", unit)
    fields = {}
    for line in response.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _STATES:
            fields[key] = value
    if set(fields) != set(_STATES) or fields["LoadState"] == "not-found":
        raise AgentError("systemd service was not found or could not be read")
    return {"unit": unit, **fields}


def service(unit: str, action: str) -> dict:
    if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
        raise AgentError("expected an exact systemd service unit")
    if not isinstance(action, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", action):
        raise AgentError("expected a systemctl verb")
    if action != "status":
        _systemctl(action, "--", unit)
    result = _status(unit)
    if action == "stop" and result["ActiveState"] != "inactive":
        raise AgentError("systemd did not confirm the stopped state")
    if action == "start" and result["ActiveState"] not in {"active", "inactive"}:
        raise AgentError("systemd did not confirm the start result")
    return result


def dispatch(request) -> dict:
    if isinstance(request, dict) and set(request) == {"operation"}:
        if request["operation"] == "health":
            return {"status": "ok", "protocol": _PROTOCOL_VERSION}
        if request["operation"] == "version":
            return {"agent": "homelab-commander-host-agent",
                    "version": _AGENT_VERSION, "protocol": _PROTOCOL_VERSION}
    if not isinstance(request, dict) or set(request) != {"operation", "unit", "action"} or request["operation"] != "service":
        raise AgentError("unsupported host-agent request")
    return service(request["unit"], request["action"])


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise AgentError("host-agent request too large")
        result = dispatch(json.loads(raw))
        print(json.dumps({"result": result}))
        return 0
    except (ValueError, RecursionError):
        print(json.dumps({"error": "invalid host-agent request"}))
    except AgentError as error:
        print(json.dumps({"error": str(error)}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
