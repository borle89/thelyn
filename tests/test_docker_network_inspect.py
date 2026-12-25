import unittest
from unittest.mock import patch
from homelab_commander.docker import Docker, DockerError


NETWORK, FIRST, SECOND = (ch * 64 for ch in "abc")


class NetworkInspectTests(unittest.TestCase):
    def setUp(self):
        self.docker = Docker("/tmp/docker-test.sock")
        self.response = {"Name": "fixture", "Id": NETWORK, "Driver": "bridge", "Scope": "local",
                         "Internal": True, "Containers": {SECOND: {"IPv4Address": "192.0.2.17"},
                                                           FIRST: {"Name": "secret-ish"}},
                         "IPAM": {"Config": ["private"]}, "Options": {"token": "never return"}}

    def test_exact_projection(self):
        with patch.object(self.docker, "_request", return_value=self.response) as engine:
            self.assertEqual(self.docker.inspect_network("fixture"), {
                "id": NETWORK, "driver": "bridge", "scope": "local", "internal": True,
                "container_ids": [FIRST, SECOND]})
            engine.assert_called_once_with("GET", "/networks/fixture", (200,))

    def test_invalid_selector_and_mismatched_response(self):
        with patch.object(self.docker, "_request", return_value=self.response) as engine:
            with self.assertRaises(DockerError):
                self.docker.inspect_network("../fixture")
            engine.assert_not_called()
            with self.assertRaises(DockerError):
                self.docker.inspect_network("wrong")

    def test_invalid_metadata_and_attachment_fail(self):
        for update in ({"Driver": "not a driver"}, {"Internal": 1}, {"Containers": {"secret": {}}}):
            with patch.object(self.docker, "_request", return_value={**self.response, **update}):
                with self.assertRaises(DockerError):
                    self.docker.inspect_network(NETWORK)
