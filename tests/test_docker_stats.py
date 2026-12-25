import unittest
from unittest.mock import patch

from homelab_commander.docker import Docker, DockerError

CID = "a" * 64

class StatsTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_stats_uses_exact_id_and_returns_only_allowed_counters(self):
        sample = {"id": CID, "cpu_stats": {"cpu_usage": {"total_usage": 4}},
                  "memory_stats": {"usage": 0, "limit": 16}, "pids_stats": {"current": 3},
                  "name": "/name", "extra": "not-returned"}
        with patch.object(self.engine, "inspect", return_value={"id": CID}) as inspect, \
             patch.object(self.engine, "_request", return_value=sample) as request:
            self.assertEqual(self.engine.stats("name"), {"id": CID, "cpu_total_ns": 4,
                             "memory_usage_bytes": 0, "memory_limit_bytes": 16, "pids_current": 3})
        inspect.assert_called_once_with("name")
        request.assert_called_once_with("GET", f"/containers/{CID}/stats?stream=false&one-shot=true", (200,))

    def test_absence_or_bad_values_are_not_zero(self):
        with patch.object(self.engine, "inspect", return_value={"id": CID}), \
             patch.object(self.engine, "_request", return_value={"id": CID, "pids_stats": {"current": True}}):
            self.assertIsNone(self.engine.stats("name")["pids_current"])
            self.assertIsNone(self.engine.stats("name")["memory_usage_bytes"])

    def test_refuses_wrong_id(self):
        with patch.object(self.engine, "inspect", return_value={"id": CID}), \
             patch.object(self.engine, "_request", return_value={"id": "b" * 64}):
            with self.assertRaises(DockerError):
                self.engine.stats("name")
