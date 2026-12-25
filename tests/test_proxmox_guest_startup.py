import json
from unittest.mock import patch, call
from unittest import TestCase, FunctionTestCase

from homelab_commander import proxmox_guest_startup as m

BASE = {"node":"pve", "kind":"vm", "vmid":100, "digest":"a"*40}

def test_vm_settings():
    with patch.object(m, "_api", side_effect=[None, {"onboot":1,"startup":"2,up=0","digest":"b"*40}]) as api:
        result = json.loads(m.guest_startup({**BASE,"onboot":True,"startup":{"order":2,"up":0}}))
    path = "/nodes/pve/qemu/100/config"
    assert api.call_args_list == [call(path,update=True,form={"digest":"a"*40,"onboot":"1","startup":"order=2,up=0"}),call(path)]
    assert result["startup"] == {"order":2,"up":0}

def test_lxc_reset():
    with patch.object(m, "_api", side_effect=[None, {"digest":"b"*40}]) as api:
        result = json.loads(m.guest_startup({**BASE,"kind":"container","onboot":False,"startup":None}))
    assert api.call_args_list[0] == call("/nodes/pve/lxc/100/config",update=True,form={"digest":"a"*40,"onboot":"0","delete":"startup"})
    assert result["startup"] is None and result["onboot"] is False

def test_invalid_and_mismatched_readback():
    with patch.object(m,"_api", side_effect=[None,{"digest":"b"*40,"startup":"order=2,up=9"}]) as api:
        with TestCase().assertRaises(m.ProxmoxAdminError):
            m.guest_startup({**BASE,"startup":{"order":True}})
        api.assert_not_called()
        with TestCase().assertRaisesRegex(m.ProxmoxAdminError,"did not confirm"):
            m.guest_startup({**BASE,"startup":{"order":2}})


def test_config_reports_startup_for_reversal():
    from homelab_commander import proxmox_admin as admin
    with patch.object(admin, "_api", return_value={"digest": "a"*40, "onboot": 1, "startup": "order=2,up=0"}):
        result = json.loads(admin.guest_config({"node": "pve", "kind": "vm", "vmid": 100}))
    assert result["onboot"] is True and result["startup"] == {"order": 2, "up": 0}


def load_tests(_loader, suite, _pattern):
    for test in (test_vm_settings, test_lxc_reset, test_invalid_and_mismatched_readback,
                 test_config_reports_startup_for_reversal):
        suite.addTest(FunctionTestCase(test))
    return suite
