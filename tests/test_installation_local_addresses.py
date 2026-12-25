"""First-setup IP candidate evidence, not application-container discovery."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from homelab_commander import installation_inventory as inventory


class InstallationAddresses(unittest.TestCase):
    def test_scoped_host_addresses(self):
        def iface(name, *values, flags=None):
            return {"ifname": name, "flags": flags or ["UP"],
                    "addr_info": [{"scope": "global", "local": val} for val in values]}
        interfaces = [
            iface("lo", "127.0.0.1", "::1", flags=["UP", "LOOPBACK"]),
            iface("eth0", "192.168.42.2", "fd00::2", "198.51.100.1", "2001:4860::1", "fe80::1"),
            iface("vmbr0", "10.0.0.5", "192.168.42.2", "fd00::2"),
            iface("docker0", "172.17.0.1"), iface("br-123456abcdef", "172.19.0.1"),
            iface("veth0", "172.20.0.2"), iface("cni0", "10.2.0.1"),
            iface("eth1", "192.168.99.2", flags=["BROADCAST"]),
            {"ifname": "eth0", "flags": ["UP"], "addr_info": [
                {"scope": "global", "local": "fd00::7", "tentative": True},
                {"scope": "global", "local": "fd00::8", "preferred_life_time": 0},
                {"scope": "link", "local": "169.254.1.1"},
            ]},
        ]
        self.assertEqual(inventory._address_candidates(interfaces, {"eth0"}),
                         ["192.168.42.2", "10.0.0.5", "fd00::2"])

    def test_profile_backward_compatibility_and_freshness(self):
        now = datetime.now(timezone.utc)
        record = {"schema_version": 1, "scope": "installation-os",
                  "observed_at": now.isoformat(), "hostname": "installation",
                  "operating_system": "Linux", "platform": "amd64",
                  "logical_cpus": 4, "memory_bytes": 1000, "root_total_bytes": 1000,
                  "package_managers": [], "runtimes": []}
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "installation-host.json"
            with patch.dict(os.environ, {inventory.INSTALL_HOST_PROFILE_ENV: str(file)}):
                self.assertEqual(inventory.local_host_addresses(), [])
                file.write_text(json.dumps(record))
                self.assertEqual(inventory.read(file)[1], "observed")
                self.assertEqual(inventory.local_host_addresses(), [])
                record["local_addresses"] = ["192.168.2.3", "fd00::1"]
                file.write_text(json.dumps(record))
                self.assertEqual(inventory.local_host_addresses(), record["local_addresses"])
                self.assertEqual(inventory.local_host_addresses(clock=lambda: now + timedelta(days=2)), [])
                self.assertEqual(inventory.local_host_addresses(clock=lambda: now - timedelta(seconds=1)), [])
                for invalid in (["8.8.8.8"], [None], ["fd00:0::1"], ["192.168.2.3"] * 2,
                                ["fe80::1%eth0"], ["172.18.0.3", "bad"]):
                    record["local_addresses"] = invalid
                    file.write_text(json.dumps(record))
                    self.assertIsNone(inventory.read(file))
                    self.assertEqual(inventory.local_host_addresses(), [])

    def test_missing_ip_tool_no_guess(self):
        with patch.object(inventory.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(inventory._collect_local_addresses(), [])

if __name__ == "__main__":
    unittest.main()
