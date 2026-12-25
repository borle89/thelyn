import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "packaging/smoke_proxmox_read.py"
spec = importlib.util.spec_from_file_location("smoke_proxmox_read", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProxmoxReadSmokeTests(unittest.TestCase):
    def test_exact_target_over_installed_protocol(self):
        node, vmid = "test-node", 701
        target = {"node": node, "kind": "container", "vmid": vmid}
        results = ({**target, "status": "running"}, {**target, "status": "running"})

        def simulated(argv, **kwargs):
            self.assertEqual(argv, ["/test/bin/homelab-commander-mcp"])
            frames = [json.loads(line) for line in kwargs["input"].splitlines()]
            self.assertEqual([frame["params"]["name"] for frame in frames[2:]],
                             ["operation_query", "operation_query"])
            self.assertEqual([frame["params"]["arguments"] for frame in frames[2:]], [
                {"operation": "proxmox.proxmox_guest_status", "parameters": target},
                {"operation": "proxmox.proxmox_guest_usage", "parameters": target},
            ])
            replies = [{"id": 1, "result": {"protocolVersion": "2025-06-18"}}]
            replies.extend({"id": i, "result": {"content": [{"type": "text", "text": json.dumps(value)}]}}
                           for i, value in enumerate(results, 2))
            return subprocess.CompletedProcess(argv, 0, "\n".join(map(json.dumps, replies)), "")

        with patch.object(probe.subprocess, "run", side_effect=simulated):
            self.assertTrue(probe.smoke(["/test/bin/homelab-commander-mcp"], node, "lxc", vmid))
            self.assertTrue(probe.smoke(["/test/bin/homelab-commander-mcp"], node, "container", vmid))
            results[1]["vmid"] += 1
            self.assertFalse(probe.smoke(["/test/bin/homelab-commander-mcp"], node, "lxc", vmid))
