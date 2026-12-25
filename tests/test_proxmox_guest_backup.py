import json
import unittest
from unittest.mock import call, patch

from homelab_commander import proxmox_guest_backup as backup

ARGS = {"node": "lab", "kind": "vm", "vmid": 101, "storage": "pbs"}
GUEST = {"status": "running", "vmid": 101}
STORES = [{"storage": "pbs", "active": 1, "enabled": 1}]
TASK = "UPID:lab:000AA:000BC:000DD:vzdump:101:operator@pve!api:"


class BackupTests(unittest.TestCase):
    def test_exact_guest_and_non_pruning_form(self):
        for kind, route in (("vm", "qemu"), ("container", "lxc")):
            with self.subTest(kind=kind), patch.object(backup, "_api", side_effect=[GUEST, STORES, TASK]) as api:
                result = json.loads(backup.guest_backup(ARGS | {"kind": kind}))
                self.assertEqual(api.call_args_list, [
                    call(f"/nodes/lab/{route}/101/status/current"), call("/nodes/lab/storage?content=backup"),
                    call("/nodes/lab/vzdump", submit=True, form={
                        "vmid": "101", "storage": "pbs", "mode": "snapshot", "compress": "zstd", "remove": "0",
                    }),
                ])
                self.assertEqual(result["state"], "submitted")
                self.assertEqual(result["task"], TASK)

    def test_rejects_broad_or_malformed_requests_before_wire(self):
        with patch.object(backup, "_api") as api:
            for changes in ({"vmid": "101,102"}, {"vmid": True}, {"storage": "x/y"},
                            {"node": "../wrong"}, {"all": True}, {"remove": True}):
                with self.assertRaises(backup.ProxmoxAdminError):
                    backup.guest_backup(ARGS | changes)
        api.assert_not_called()

    def test_wrong_guest_or_inactive_storage_never_submits(self):
        with patch.object(backup, "_api", return_value={"status": "running", "vmid": 102}) as api:
            with self.assertRaises(backup.ProxmoxAdminError):
                backup.guest_backup(ARGS)
            self.assertEqual(api.call_count, 1)
        with patch.object(backup, "_api", side_effect=[GUEST, [{"storage": "pbs", "active": 0}]]) as api:
            with self.assertRaises(backup.ProxmoxAdminError):
                backup.guest_backup(ARGS)
            self.assertEqual(api.call_count, 2)

    def test_ambiguous_or_mismatched_response_not_retried(self):
        for response in ("OK", TASK.replace(":101:", ":102:"), TASK.replace(":lab:", ":elsewhere:")):
            with patch.object(backup, "_api", side_effect=[GUEST, STORES, response]) as api:
                with self.assertRaisesRegex(backup.ProxmoxAdminError, "inspect before retrying"):
                    backup.guest_backup(ARGS)
                self.assertEqual(api.call_count, 3)
