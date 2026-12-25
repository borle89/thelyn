import json
import unittest
from unittest.mock import call, patch

from homelab_commander import proxmox_qemu_pause as pause

ARGS = {"node": "lab", "vmid": 101, "action": "suspend"}


class PauseTests(unittest.TestCase):
    def test_exact_vm_action_and_upid(self):
        for action, state, worker in (("suspend", "running", "qmpause"), ("resume", "paused", "qmresume")):
            task = f"UPID:lab:000AA:000BC:000DD:{worker}:101:operator@pve!api:"
            with self.subTest(action=action), patch.object(
                    pause, "_api", side_effect=[{"status": "running", "qmpstatus": state}, task]) as api:
                self.assertEqual(json.loads(pause.qemu_pause(ARGS | {"action": action})),
                                 {"state": "submitted", "node": "lab", "task": task})
                self.assertEqual(api.call_args_list, [
                    call("/nodes/lab/qemu/101/status/current"),
                    call(f"/nodes/lab/qemu/101/status/{action}", submit=True),
                ])

    def test_unsupported_options_do_not_call_provider(self):
        with patch.object(pause, "_api") as api:
            for changes in ({"kind": "container"}, {"todisk": 1}, {"vmid": True}, {"node": "../wrong"}):
                with self.assertRaises(pause.ProxmoxAdminError):
                    pause.qemu_pause(ARGS | changes)
        api.assert_not_called()

    def test_resume_never_requests_start_of_hibernated_guest(self):
        with patch.object(pause, "_api", return_value={"status": "stopped", "lock": "suspended"}) as api:
            with self.assertRaises(pause.ProxmoxAdminError):
                pause.qemu_pause(ARGS | {"action": "resume"})
        api.assert_called_once_with("/nodes/lab/qemu/101/status/current")

    def test_wrong_task_rejected_without_retry(self):
        with patch.object(pause, "_api", side_effect=[{"status": "running", "qmpstatus": "running"},
                "UPID:lab:000AA:000BC:000DD:qmpause:102:operator@pve:"]) as api:
            with self.assertRaisesRegex(pause.ProxmoxAdminError, "check before retrying"):
                pause.qemu_pause(ARGS)
        self.assertEqual(api.call_count, 2)
