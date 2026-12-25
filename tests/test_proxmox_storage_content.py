import json
import unittest
from unittest.mock import patch

from homelab_commander import proxmox_storage_content as view


class StorageContentTests(unittest.TestCase):
    def test_exact_url_and_typed_projection(self):
        with patch.object(view, "_api", return_value=[
            {"volid": "pbs:backup/vm/101/2026-03-19T02:00:00Z", "size": 123,
             "protected": 1, "content": "backup", "vmid": 101, "notes": "private text"},
        ]) as api:
            output = json.loads(view.storage_content({"node": "lab", "storage": "pbs", "vmid": 101, "content": "backup"}))
        api.assert_called_once_with("/nodes/lab/storage/pbs/content?content=backup&vmid=101")
        self.assertEqual(output["items"], [{"volid": "pbs:backup/vm/101/2026-03-19T02:00:00Z",
                                           "content": "backup", "size": 123, "protected": True, "vmid": 101}])
        self.assertFalse(output["truncated"])

    def test_invalid_args_do_not_query_provider(self):
        with patch.object(view, "_api") as api:
            for changes in ({"node": "../wrong"}, {"storage": "one/two"}, {"vmid": True},
                            {"content": "images&vmid=101"}, {"unexpected": True}):
                with self.assertRaises(view.ProxmoxAdminError):
                    view.storage_content({"node": "lab", "storage": "pbs"} | changes)
        api.assert_not_called()

    def test_bad_provider_rows_refused(self):
        for response in ({}, [{}], [{"volid": "other:backup/vm/101"}]):
            with patch.object(view, "_api", return_value=response):
                with self.assertRaises(view.ProxmoxAdminError):
                    view.storage_content({"node": "lab", "storage": "pbs"})

    def test_page_bound_explicit(self):
        with patch.object(view, "_MAX_ITEMS", 1), patch.object(view, "_api", return_value=[
            {"volid": "pbs:one"}, {"volid": "pbs:two"},
        ]):
            output = json.loads(view.storage_content({"node": "lab", "storage": "pbs"}))
        self.assertEqual(output["items"], [{"volid": "pbs:one"}])
        self.assertTrue(output["truncated"])
