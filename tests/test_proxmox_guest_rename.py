import json
import unittest
from unittest.mock import call, patch

from homelab_commander import proxmox_guest_rename as rename

ARGS = {"node": "lab", "kind": "vm", "vmid": 101, "digest": "a" * 40, "name": "new.lab"}


class RenameTests(unittest.TestCase):
    def test_exact_digest_and_kind_specific_provider_field(self):
        for kind, route, field in (("vm", "qemu", "name"), ("container", "lxc", "hostname")):
            with self.subTest(kind=kind), patch.object(rename, "_api", side_effect=[
                None, {field: "new.lab", "digest": "b" * 40, "description": "not-returned"},
            ]) as api:
                outcome = json.loads(rename.guest_rename(ARGS | {"kind": kind}))
                path = f"/nodes/lab/{route}/101/config"
                self.assertEqual(api.call_args_list, [
                    call(path, update=True, form={"digest": "a" * 40, field: "new.lab"}), call(path)])
                self.assertEqual(outcome, {"state": "configured", "node": "lab", "kind": kind,
                                           "vmid": 101, field: "new.lab", "digest": "b" * 40})

    def test_invalid_args_never_reach_provider(self):
        with patch.object(rename, "_api") as api:
            for changes in ({"node": "../wrong"}, {"digest": "bad"}, {"name": "name&other"},
                            {"name": "one..two"}, {"vmid": True}, {"extra": True}):
                with self.assertRaises(rename.ProxmoxAdminError):
                    rename.guest_rename(ARGS | changes)
        api.assert_not_called()

    def test_provider_rejection_does_not_retry_or_claim_success(self):
        with patch.object(rename, "_api", side_effect=rename.ProxmoxAdminError("conflict")) as api:
            with self.assertRaisesRegex(rename.ProxmoxAdminError, "conflict"):
                rename.guest_rename(ARGS)
        self.assertEqual(api.call_count, 1)

    def test_wrong_readback_not_reported_as_configured(self):
        with patch.object(rename, "_api", side_effect=[None, {"name": "old", "digest": "b" * 40}]):
            with self.assertRaisesRegex(rename.ProxmoxAdminError, "inspect before retrying"):
                rename.guest_rename(ARGS)
