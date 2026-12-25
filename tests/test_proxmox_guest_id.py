import json
from unittest import TestCase
from unittest.mock import patch
from homelab_commander import proxmox_guest_id as m

class GuestIdTests(TestCase):
    def test_advisory_numeric_or_string(self):
        with patch.object(m,"_api",side_effect=[104,"105"]) as api:
            assert json.loads(m.guest_id({})) == {"vmid":104,"state":"available_at_query","reserved":False}
            assert json.loads(m.guest_id({"vmid":105}))["vmid"] == 105
            assert [x.args[0] for x in api.call_args_list] == ["/cluster/nextid","/cluster/nextid?vmid=105"]

    def test_bad_input_no_request(self):
        with patch.object(m,"_api") as api:
            for args in ({"vmid":True},{"vmid":99},{"vmid":"100"},{"vmid":1000000000}):
                with self.assertRaises(m.ProxmoxAdminError):
                    m.guest_id(args)
            api.assert_not_called()

    def test_mismatch_and_error_are_not_availability(self):
        with patch.object(m,"_api",side_effect=[101,m.ProxmoxAdminError("Proxmox request failed")]):
            for _ in range(2):
                with self.assertRaises(m.ProxmoxAdminError):
                    m.guest_id({"vmid":100})
