"""Both initial providers in one stdio process, with deterministic test backends."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_FIXTURE = """
from unittest.mock import patch
from homelab_commander.docker import Docker
from homelab_commander.server import main

cid = "f" * 64
running = False
def docker(self, method, path, expected, **kwargs):
    global running
    if method == "POST" and path == f"/containers/{cid}/start":
        running = True
        return None
    if method == "GET" and path in ("/containers/fixture/json", f"/containers/{cid}/json"):
        return {"Id": cid, "Name": "/fixture", "State": {
            "Status": "running" if running else "exited", "Running": running}}
    raise AssertionError((method, path))

def proxmox(path, *, submit=False):
    if submit and path == "/nodes/lab/lxc/210/status/start":
        return "UPID:lab:01:02:03:vzstart:210:fixture@lab:"
    if not submit and path == "/nodes/lab/qemu/211/status/current":
        return {"status": "stopped"}
    raise AssertionError((submit, path))

with patch.object(Docker, "_request", docker), patch("homelab_commander.proxmox_admin._api", proxmox):
    raise SystemExit(main())
"""


class FirstAdminTest(unittest.TestCase):
    def test_proxmox_and_docker_actions_share_one_configured_mcp(self):
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "operation_query",
                "arguments": {"operation": "proxmox.proxmox_guest_status", "parameters": {"node": "lab", "kind": "vm", "vmid": 211}}}},
            {"id": 4, "method": "tools/call", "params": {"name": "operation_job",
                "arguments": {"operation": "proxmox.proxmox_guest_power", "parameters": {"node": "lab", "kind": "container", "vmid": 210, "action": "start"}}}},
            {"id": 5, "method": "tools/call", "params": {"name": "operation_execute",
                "arguments": {"operation": "docker.docker_start_container", "parameters": {"container": "fixture"}}}},
            {"id": 6, "method": "tools/call", "params": {"name": "operation_discover", "arguments": {}}},
        ]
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOMELAB_COMMANDER_")}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        env["HOMELAB_COMMANDER_DOCKER_SOCKET"] = "/tmp/fixture-engine.sock"
        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "proxmox.json"
            config.write_text('{"url":"https://lab.invalid:8006","credential_ref":"fixture"}')
            config.chmod(0o600)
            env["HOMELAB_COMMANDER_PROXMOX_CONFIG"] = str(config)
            run = subprocess.run(
                [sys.executable, "-B", "-c", _FIXTURE], cwd=work, env=env, text=True,
                input="".join(json.dumps({"jsonrpc": "2.0", **msg})+"\n" for msg in requests),
                capture_output=True, timeout=15,
            )
        self.assertEqual(run.returncode, 0, run.stderr)
        results = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
        tools = {item["name"] for item in results[2]["tools"]}
        self.assertEqual(tools, {"operation_discover", "operation_query", "operation_execute",
                                 "operation_job", "operation_transfer", "operation_configure"})
        discovered = json.loads(results[6]["content"][0]["text"])["operations"]
        routes = {entry["id"]: entry["tool"] for entry in discovered}
        self.assertEqual(routes["proxmox.proxmox_guest_status"], "operation_query")
        self.assertEqual(routes["proxmox.proxmox_guest_power"], "operation_job")
        self.assertEqual(routes["docker.docker_start_container"], "operation_execute")
        for i in (3, 4, 5):
            self.assertFalse(results[i]["isError"], results[i])
        self.assertEqual(json.loads(results[3]["content"][0]["text"])["status"], "stopped")
        self.assertEqual(json.loads(results[4]["content"][0]["text"])["state"], "submitted")
        self.assertTrue(json.loads(results[5]["content"][0]["text"])["running"])
