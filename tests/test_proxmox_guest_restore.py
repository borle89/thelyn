import json
import unittest
from unittest.mock import patch

from homelab_commander import proxmox_guest_restore as restore

BASE = {"node": "lab", "kind": "vm", "vmid": 102, "storage": "data",
        "volume": "pbs:backup/vm/101/2026-03-19T02:00:00Z"}
TASK = "UPID:lab:000AA:000BC:000DD:qmrestore:102:operator@pve!api:"


class RestoreTests(unittest.TestCase):
    def test_exact_source_and_provider_no_overwrite_form(self):
        for kind, route, archive, worker in (
            ("vm", "qemu", "archive", "qmrestore"),
            ("container", "lxc", "ostemplate", "vzrestore"),
        ):
            args = BASE | {"kind": kind, "volume": BASE["volume"].replace("/vm/", "/ct/") if kind == "container" else BASE["volume"]}
            task = TASK.replace("qmrestore", worker)
            with self.subTest(kind=kind), patch.object(restore, "_api", side_effect=[
                [{"volid": args["volume"]}], [{"storage": "data", "active": 1}], 102, task,
            ]) as api:
                self.assertEqual(json.loads(restore.guest_restore(args))["state"], "submitted")
                form = {"vmid": "102", "force": "0", "start": "0", "storage": "data", archive: args["volume"]}
                if kind == "container":
                    form["restore"] = "1"
                api.assert_called_with(f"/nodes/lab/{route}", submit=True, form=form)

    def test_existing_destination_or_unknown_volume_never_posts(self):
        with patch.object(restore, "_api", side_effect=[
            [{"volid": BASE["volume"]}], [{"storage": "data", "active": 1}], None,
        ]) as api:
            with self.assertRaises(restore.ProxmoxAdminError):
                restore.guest_restore(BASE)
            self.assertEqual(api.call_count, 3)
        with patch.object(restore, "_api", return_value=[{"volid": BASE["volume"] + "x"}]) as api:
            with self.assertRaises(restore.ProxmoxAdminError):
                restore.guest_restore(BASE)
            self.assertEqual(api.call_count, 1)

    def test_invalid_args_never_use_transport(self):
        with patch.object(restore, "_api") as api:
            for changes in ({"volume": "/tmp/file"}, {"volume": "pbs:../../archives/file"}, {"kind": "container"},
                            {"vmid": True}, {"force": 1}):
                with self.assertRaises(restore.ProxmoxAdminError):
                    restore.guest_restore(BASE | changes)
        api.assert_not_called()

    def test_task_must_succeed_and_destination_must_be_stopped(self):
        selector = {"node": "lab", "kind": "vm", "vmid": 102, "task": TASK}
        with patch.object(restore, "_api", side_effect=[
            {"upid": TASK, "status": "stopped", "exitstatus": "OK"}, {"vmid": 102, "status": "stopped"},
        ]) as api:
            self.assertEqual(json.loads(restore.guest_restore_status(selector))["state"], "restored")
            api.assert_called_with("/nodes/lab/qemu/102/status/current")
        with patch.object(restore, "_api", return_value={"upid": TASK, "status": "stopped", "exitstatus": "error: private"}) as api:
            result = restore.guest_restore_status(selector)
            self.assertEqual(json.loads(result)["state"], "failed")
            self.assertNotIn("private", result)
            self.assertEqual(api.call_count, 1)

    def test_exact_task_and_explicit_integer_destination_identity(self):
        selector = {"node": "lab", "kind": "vm", "vmid": 102, "task": TASK}
        done = {"upid": TASK, "status": "stopped", "exitstatus": "OK"}
        with patch.object(restore, "_api", return_value=done | {"upid": TASK.replace(":102:", ":103:")}) as api:
            with self.assertRaises(restore.ProxmoxAdminError):
                restore.guest_restore_status(selector)
            self.assertEqual(api.call_count, 1)
        for guest in ({"status": "stopped"}, {"vmid": "102", "status": "stopped"},
                      {"vmid": 102, "status": "running"}):
            with patch.object(restore, "_api", side_effect=[done, guest]):
                with self.assertRaisesRegex(restore.ProxmoxAdminError, "destination is not confirmed"):
                    restore.guest_restore_status(selector)
