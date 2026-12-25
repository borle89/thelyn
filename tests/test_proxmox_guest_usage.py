import json
import unittest
from unittest.mock import patch

from homelab_commander import proxmox_admin


class ProxmoxUsageTests(unittest.TestCase):
    def test_exact_vm_or_lxc_path_and_bounded_result(self):
        for kind, route in (("vm", "qemu"), ("container", "lxc")):
            args = {"node": "lab", "kind": kind, "vmid": 101}
            provider = {"status": "running", "cpu": .25, "cpus": 2, "mem": 1024, "maxmem": 4096,
                        "disk": 17, "maxdisk": 99, "uptime": 123, "netin": 35, "netout": 55,
                        "name": "unknown", "password": "discard"}
            with self.subTest(kind=kind), patch.object(proxmox_admin, "_api", return_value=provider) as api:
                self.assertEqual(json.loads(proxmox_admin.guest_usage(args)),
                                 {**args, "status": "running", "cpu_fraction": .25, "cpu_count": 2,
                                  "memory_used_bytes": 1024, "memory_limit_bytes": 4096,
                                  "disk_used_bytes": 17, "disk_capacity_bytes": 99,
                                  "uptime_seconds": 123, "network_received_bytes": 35, "network_sent_bytes": 55})
                api.assert_called_once_with(f"/nodes/lab/{route}/101/status/current")

    def test_missing_and_invalid_metrics_are_omitted_but_actual_zero_is_kept(self):
        args = {"node": "lab", "kind": "vm", "vmid": 101}
        with patch.object(proxmox_admin, "_api", return_value={"status": "stopped", "cpu": float("nan"),
                                                              "mem": True, "disk": -1, "uptime": 0}):
            self.assertEqual(json.loads(proxmox_admin.guest_usage(args)),
                             {**args, "status": "stopped", "uptime_seconds": 0})

    def test_invalid_args_do_not_dispatch(self):
        args = {"node": "lab", "kind": "vm", "vmid": 101}
        with patch.object(proxmox_admin, "_api") as api:
            for invalid in ({**args, "vmid": True}, {**args, "node": "../bad"}, {**args, "mode": "write"}):
                with self.assertRaises(proxmox_admin.ProxmoxAdminError):
                    proxmox_admin.guest_usage(invalid)
            api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
