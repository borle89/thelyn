import unittest
from unittest.mock import patch
from homelab_commander.docker import Docker

CID = "a" * 64


class DockerResourceReadTests(unittest.TestCase):
    def test_exact_projection_through_native_inspect(self):
        docker = Docker("/tmp/docker-test.sock")
        reply = {"Id": CID, "Name": "/fixture", "State": {"Status": "running", "Running": True},
                 "Config": {"Env": ["FIXTURE_SECRET=never-return"]}, "HostConfig": {
                     "Memory": 123, "MemorySwap": -1, "MemoryReservation": 0, "NanoCpus": 500_000_000,
                     "CpuQuota": -1, "CpuPeriod": 100_000, "CpuShares": 512, "Binds": ["/private"]}}
        with patch.object(docker, "_request", return_value=reply) as engine:
            self.assertEqual(docker.configured_resources("fixture"), {
                "id": CID, "memory_bytes": 123, "memory_swap_bytes": -1, "memory_reservation_bytes": 0,
                "nano_cpus": 500_000_000, "cpu_quota_us": -1, "cpu_period_us": 100_000, "cpu_shares": 512})
            engine.assert_called_once_with("GET", "/containers/fixture/json", (200,))

    def test_invalid_or_unavailable_values_do_not_look_zero(self):
        docker = Docker("/tmp/docker-test.sock")
        reply = ({"id": CID}, {"HostConfig": {"Memory": True, "CpuShares": -5, "NanoCpus": 0}})
        with patch.object(docker, "_inspect", return_value=reply):
            got = docker.configured_resources(CID)
        self.assertIsNone(got["memory_bytes"])
        self.assertIsNone(got["cpu_shares"])
        self.assertIsNone(got["memory_swap_bytes"])
        self.assertEqual(got["nano_cpus"], 0)
