import json
from unittest import TestCase
from unittest.mock import patch

from homelab_commander import proxmox_guest_pending as m

GUEST = {"node":"pve","kind":"vm","vmid":100}

class PendingTests(TestCase):
    def test_pending(self):
        with patch.object(m,"_api",return_value=[
            {"key":"memory","value":1024},
            {"key":"ipconfig0","pending":"hidden"},
            {"key":"onboot","value":1,"pending":0},
            {"key":"scsi0","value":"hidden","delete":2},
        ]) as api:
            raw = m.guest_pending(GUEST)
            assert "hidden" not in raw
            assert json.loads(raw)["pending"] == [
                {"property":"ipconfig0","change":"add"},
                {"property":"onboot","change":"change"},
                {"property":"scsi0","change":"force_delete"},
            ]
        api.assert_called_once_with("/nodes/pve/qemu/100/pending")

    def test_empty_lxc(self):
        with patch.object(m,"_api",return_value=[]) as api:
            assert json.loads(m.guest_pending({**GUEST,"kind":"container"}))["pending"] == []
        api.assert_called_once_with("/nodes/pve/lxc/100/pending")

    def test_malformed(self):
        with patch.object(m,"_api",return_value=[{"key":"memory","pending":0},{"key":"memory","delete":1}]):
            with self.assertRaises(m.ProxmoxAdminError):
                m.guest_pending(GUEST)
