import json
import unittest
from unittest.mock import patch

from homelab_commander import proxmox_admin as pve


class ProxmoxPowerTest(unittest.TestCase):
    def test_vm_status_and_projection(self):
        with patch.object(pve, "_api", return_value={"status": "running", "other_fields": True}) as fake:
            outcome = pve.guest_status({"node": "pve", "kind": "vm", "vmid": 210})
        fake.assert_called_once_with("/nodes/pve/qemu/210/status/current")
        self.assertEqual(json.loads(outcome), {"node": "pve", "kind": "vm", "vmid": 210, "status": "running"})

    def test_container_power_does_not_claim_completed(self):
        task = "UPID:pve:00A1:0022:77:vzstart:202:operator@pve!api:"
        with patch.object(pve, "_api", return_value=task) as fake:
            outcome = pve.guest_power({"node": "pve", "kind": "container", "vmid": 202, "action": "start"})
        fake.assert_called_once_with("/nodes/pve/lxc/202/status/start", submit=True)
        self.assertEqual(json.loads(outcome), {"state": "submitted", "node": "pve", "task": task})

    def test_invalid_requests_never_touch_provider(self):
        fields = {"node": "pve", "kind": "vm", "vmid": 210, "action": "shutdown"}
        with patch.object(pve, "_api") as fake:
            for changes in ({"node": "../wrong"}, {"vmid": True}, {"kind": []}, {"action": "delete"}, {"extra": True}):
                with self.assertRaises(pve.ProxmoxAdminError):
                    pve.guest_power(fields | changes)
        fake.assert_not_called()

    def test_provider_task_reports_completion_separately(self):
        task = "UPID:pve:00A1:0022:77:qmstart:210:operator@pve!api:"
        with patch.object(pve, "_api", return_value={"status": "stopped", "exitstatus": "OK", "pid": 42}) as fake:
            outcome = pve.task_status({"node": "pve", "task": task})
        self.assertIn("%3A", fake.call_args.args[0])
        self.assertEqual(json.loads(outcome), {"status": "stopped", "exitstatus": "OK"})

    def test_snapshot_lists_and_submits_through_exact_guest_kind(self):
        target = {"node": "lab", "kind": "vm", "vmid": 210}
        with patch.object(pve, "_api", return_value=[{"name": "before", "snaptime": 12}, {"name": "current"}]) as api:
            self.assertEqual(json.loads(pve.snapshots(target)), [{"name": "before", "snaptime": 12}])
        api.assert_called_once_with("/nodes/lab/qemu/210/snapshot")
        task = "UPID:lab:01:02:03:vzsnapshot:210:fixture@lab:"
        with patch.object(pve, "_api", return_value=task) as api:
            result = json.loads(pve.snapshot_create({**target, "kind": "container", "snapshot": "before"}))
        api.assert_called_once_with("/nodes/lab/lxc/210/snapshot", submit=True, form={"snapname": "before"})
        self.assertEqual(result["state"], "submitted")

    def test_invalid_snapshot_names_do_not_submit(self):
        with patch.object(pve, "_api") as api:
            for name in ("current", "../before", True):
                with self.assertRaises(pve.ProxmoxAdminError):
                    pve.snapshot_create({"node": "lab", "kind": "vm", "vmid": 210, "snapshot": name})
        api.assert_not_called()

    def test_exact_snapshot_rollback_and_node_storage_projection(self):
        target = {"node": "lab", "kind": "vm", "vmid": 210, "snapshot": "before"}
        task = "UPID:lab:01:02:03:qmrollback:210:fixture@lab:"
        with patch.object(pve, "_api", return_value=task) as api:
            result = json.loads(pve.snapshot_rollback(target))
        api.assert_called_once_with("/nodes/lab/qemu/210/snapshot/before/rollback", submit=True)
        self.assertEqual(result["state"], "submitted")
        with patch.object(pve, "_api", return_value=[{"storage": "data", "active": 1, "other": "skip"}]) as api:
            self.assertEqual(json.loads(pve.node_storage({"node": "lab"})), [{"storage": "data", "active": 1}])
        api.assert_called_once_with("/nodes/lab/storage")

    def test_guest_resource_write_forwards_digest_and_checks_values(self):
        target = {"node": "lab", "kind": "vm", "vmid": 210, "digest": "a" * 40, "memory": 4096}
        with patch.object(pve, "_api", side_effect=[None, {"memory": "4096", "digest": "b" * 40}]) as api:
            result = json.loads(pve.guest_resources(target))
        self.assertEqual(api.call_args_list[0].args, ("/nodes/lab/qemu/210/config",))
        self.assertEqual(api.call_args_list[0].kwargs, {"update": True, "form": {"digest": "a" * 40, "memory": "4096"}})
        self.assertEqual(result["state"], "configured")

    def test_exact_clone_payload_and_matching_post_clone_readback(self):
        target = {"node": "lab", "kind": "container", "vmid": 210, "newid": 212,
                  "name": "new-guest", "storage": "data"}
        task = "UPID:lab:01:02:03:vzclone:210:fixture@lab:"
        with patch.object(pve, "_api", return_value=task) as api:
            self.assertEqual(json.loads(pve.guest_clone(target))["state"], "submitted")
        api.assert_called_once_with("/nodes/lab/lxc/210/clone", submit=True,
                                    form={"newid": "212", "full": "1", "storage": "data", "hostname": "new-guest"})
        ref = {key: value for key, value in target.items() if key != "storage"} | {"task": task}
        with patch.object(pve, "_api", side_effect=[{"status": "stopped", "exitstatus": "OK"},
                                                    {"hostname": "new-guest"}, {"status": "stopped"}]) as api:
            self.assertEqual(json.loads(pve.guest_clone_check(ref))["state"], "verified")
        self.assertEqual(api.call_args_list[1].args, ("/nodes/lab/lxc/212/config",))
        self.assertEqual(api.call_args_list[2].args, ("/nodes/lab/lxc/212/status/current",))

    def test_clone_conflicts_or_wrong_tasks_are_not_retried(self):
        target = {"node": "lab", "kind": "vm", "vmid": 210, "newid": 212,
                  "name": "new-guest", "storage": "data"}
        task = "UPID:lab:01:02:03:qmclone:999:fixture@lab:"
        with patch.object(pve, "_api", return_value=task) as api:
            with self.assertRaises(pve.ProxmoxAdminError):
                pve.guest_clone(target)
            api.assert_called_once()
            self.assertEqual(api.call_args.kwargs["form"]["name"], "new-guest")
        with patch.object(pve, "_api") as api:
            with self.assertRaises(pve.ProxmoxAdminError):
                pve.guest_clone({**target, "newid": 210})
        api.assert_not_called()
