#!/usr/bin/env python3
"""Run a local smoke acceptance through the installed MCP stdio command."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "local-smoke", "version": "1"},
}


def request(rid, method, params=None):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg) + "\n"


def run_case(command, root, identity, label, allowed):
    case = root / label
    case.mkdir()
    policy = case / "policy.json"
    audit = case / "audit.jsonl"
    tools = ["commander_info"] if allowed else []
    policy.write_text(json.dumps({
        "version": 1,
        "identities": {identity: {"tools": tools}},
    }) + "\n", encoding="utf-8")
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("HOMELAB_COMMANDER_") and k != "PYTHONPATH"
    }
    env.update({
        "HOMELAB_COMMANDER_POLICY": str(policy),
        "HOMELAB_COMMANDER_IDENTITY": identity,
        "HOMELAB_COMMANDER_AUDIT_FILE": str(audit),
    })
    payload = (
        request(1, "initialize", INIT)
        + '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        + request(2, "tools/list")
        + request(3, "tools/call", {"name": "commander_info"})
    )
    proc = subprocess.run([command], input=payload, text=True, capture_output=True,
                          env=env, timeout=20, check=False)
    if proc.returncode != 0 or proc.stderr:
        raise RuntimeError(f"{identity}: process failed (exit {proc.returncode}): {proc.stderr.strip()}")
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    if len(replies) != 3 or [reply.get("id") for reply in replies] != [1, 2, 3]:
        raise RuntimeError(f"{identity}: unexpected MCP response stream")
    listed = replies[1].get("result", {}).get("tools")
    expected_tools = ["commander_info"] if allowed else []
    if not isinstance(listed, list) or [tool.get("name") for tool in listed] != expected_tools:
        raise RuntimeError(f"{identity}: unexpected tools/list result")
    call = replies[2].get("result")
    if not call or call.get("isError") is not (not allowed):
        decision = "allowed" if allowed else "denied"
        raise RuntimeError(f"{identity}: commander_info was not {decision}")
    records = [json.loads(line) for line in audit.read_text(encoding="ascii").splitlines()]
    if {record["identity"] for record in records} != {identity}:
        raise RuntimeError(f"{identity}: audit identity mismatch")
    expected_outcomes = ["start", "authorized", "ok", "stop"] if allowed else ["start", "denied", "stop"]
    if [r["outcome"] for r in records] != expected_outcomes:
        raise RuntimeError(f"{identity}: unexpected audit outcomes")
    if any(record["tool"] != ("-" if i in (0, len(records) - 1) else "commander_info")
           for i, record in enumerate(records)):
        raise RuntimeError(f"{identity}: unexpected audit tools")
    return policy, audit


def run_compose_schema_case(command, root):
    """Exercise the local Compose identity and Proxmox schema without calling it."""
    case = root / "case-compose-schema"
    case.mkdir()
    policy = case / "policy.json"
    audit = case / "audit.jsonl"
    identity = "local-compose"
    policy.write_text(json.dumps({
        "version": 1,
        "identities": {identity: {"tools": ["commander_info", "proxmox_list_guests"]}},
    }) + "\n", encoding="utf-8")
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("HOMELAB_COMMANDER_") and k != "PYTHONPATH"
    }
    env.update({
        "HOMELAB_COMMANDER_POLICY": str(policy),
        "HOMELAB_COMMANDER_IDENTITY": identity,
        "HOMELAB_COMMANDER_AUDIT_FILE": str(audit),
    })
    payload = (
        request(1, "initialize", INIT)
        + '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        + request(2, "tools/list")
        + request(3, "tools/call", {"name": "commander_info"})
        # Invalid arguments are rejected before the adapter or any network code runs.
        + request(4, "tools/call", {"name": "proxmox_list_guests", "arguments": {"kind": "synthetic-invalid"}})
    )
    proc = subprocess.run([command], input=payload, text=True, capture_output=True,
                          env=env, timeout=20, check=False)
    if proc.returncode != 0 or proc.stderr:
        raise RuntimeError(f"{identity}: process failed (exit {proc.returncode}): {proc.stderr.strip()}")
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    if len(replies) != 4 or [reply.get("id") for reply in replies] != [1, 2, 3, 4]:
        raise RuntimeError("local Compose identity: unexpected MCP response stream")
    listed = replies[1].get("result", {}).get("tools")
    if not isinstance(listed, list) or [tool.get("name") for tool in listed] != ["commander_info", "proxmox_list_guests"]:
        raise RuntimeError("local Compose identity: unexpected tools/list result")
    guest_tool = listed[1]
    if guest_tool.get("inputSchema") != {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": ["vm", "container"]}},
        "required": ["kind"],
        "additionalProperties": False,
    } or guest_tool.get("annotations", {}).get("readOnlyHint") is not True:
        raise RuntimeError("local Compose identity: unexpected Proxmox tool schema")
    if replies[2].get("result", {}).get("isError") is not False:
        raise RuntimeError("local Compose identity: commander_info failed")
    if replies[3].get("result", {}).get("isError") is not True:
        raise RuntimeError("local Compose identity: invalid Proxmox arguments were not rejected")
    records = [json.loads(line) for line in audit.read_text(encoding="ascii").splitlines()]
    if [r["outcome"] for r in records] != ["start", "authorized", "ok", "invalid-arguments", "stop"]:
        raise RuntimeError("local Compose identity: unexpected audit outcomes")


def main():
    command = shutil.which("homelab-commander-mcp")
    if command is None:
        print("homelab-commander-mcp not found; install the project first (see docs/INTEGRATIONS-AND-MCP.md)", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="homelab-commander-smoke-") as temp:
        root = Path(temp)
        first = run_case(command, root, "smoke-alpha", "case-allow", True)
        second = run_case(command, root, "smoke-beta", "case-deny", False)
        run_compose_schema_case(command, root)
        if first[0] == second[0] or first[1] == second[1]:
            raise RuntimeError("synthetic cases unexpectedly share configuration or audit paths")
    print("PASS: installed stdio entry enforced allow/deny policies and audit records; local Compose identity exposed the read-only Proxmox schema, and rejected invalid arguments before any adapter call; temporary files removed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
