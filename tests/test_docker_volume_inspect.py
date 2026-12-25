import unittest
from unittest.mock import patch
from homelab_commander.docker import Docker, DockerError


CID = "a" * 64
INFO = {"Name": "fixture", "Driver": "local", "Scope": "local", "CreatedAt": "1",
        "Mountpoint": "/var/lib/local", "Options": {"secret": "never return"}}


class DockerVolumeInspectTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_selected_volume_and_attachments_only(self):
        attached = {"Id": CID, "Mounts": [{"Type": "volume", "Name": "fixture", "Source": "/private"}]}
        unrelated = {"Id": "b" * 64, "Mounts": [{"Type": "bind", "Destination": "fixture"}]}
        with patch.object(self.engine, "_request", side_effect=[INFO, [attached, unrelated, attached], INFO]) as req:
            self.assertEqual(self.engine.inspect_volume("fixture"), {
                "name": "fixture", "driver": "local", "scope": "local", "container_ids": [CID]})
        self.assertTrue(all(call.args[0] == "GET" for call in req.call_args_list))

    def test_invalid_identity_is_rejected(self):
        attached = {"Id": "not-an-id", "Mounts": [{"Type": "volume", "Name": "fixture"}]}
        with patch.object(self.engine, "_request", side_effect=[INFO, [attached]]):
            with self.assertRaises(DockerError):
                self.engine.inspect_volume("fixture")

    def test_volume_changing_during_request_is_rejected(self):
        with patch.object(self.engine, "_request", side_effect=[INFO, [], {**INFO, "CreatedAt": "2"}]):
            with self.assertRaisesRegex(DockerError, "changed"):
                self.engine.inspect_volume("fixture")
