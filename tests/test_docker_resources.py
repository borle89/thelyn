import unittest
from unittest.mock import patch, call
from homelab_commander.docker import Docker, DockerError


CID = "a" * 64
OLD = {"Memory": 16 * 1024**2, "MemorySwap": 64 * 1024**2, "MemoryReservation": 0,
       "NanoCpus": 0, "CpuQuota": 0, "CpuPeriod": 0, "CpuShares": 0}
NEW = 32 * 1024**2


def observed(**settings):
    return {"id": CID}, {"HostConfig": OLD | settings}


class DockerResourceTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_exact_payload_and_verified_readback(self):
        with patch.object(self.engine, "_inspect", side_effect=[observed(), observed(Memory=NEW, NanoCpus=500_000_000)]) as inspect, \
             patch.object(self.engine, "_request") as api:
            self.assertTrue(self.engine.update_resources(CID, memory_bytes=NEW, nano_cpus=500_000_000)["changed"])
        self.assertEqual(inspect.call_args_list, [call(CID), call(CID)])
        api.assert_called_once_with("POST", f"/containers/{CID}/update", (200,),
                                    payload={"Memory": NEW, "MemorySwap": OLD["MemorySwap"], "NanoCpus": 500_000_000})

    def test_incompatible_limits_and_unchanged_do_not_write(self):
        with patch.object(self.engine, "_inspect", side_effect=[observed(), observed(MemorySwap=0), observed(CpuQuota=500)]), \
             patch.object(self.engine, "_request") as api:
            self.assertFalse(self.engine.update_resources(CID, memory_bytes=OLD["Memory"])["changed"])
            with self.assertRaises(DockerError):
                self.engine.update_resources(CID, memory_bytes=NEW)
            with self.assertRaises(DockerError):
                self.engine.update_resources(CID, nano_cpus=500_000_000)
        api.assert_not_called()

    def test_changed_unrequested_limit_fails_confirmation_without_retry(self):
        with patch.object(self.engine, "_inspect", side_effect=[observed(), observed(Memory=NEW, CpuShares=32)]), \
             patch.object(self.engine, "_request") as api:
            with self.assertRaisesRegex(DockerError, "not confirmed"):
                self.engine.update_resources(CID, memory_bytes=NEW)
        self.assertEqual(api.call_count, 1)

    def test_explicit_total_upgrades_default_swap(self):
        for swap in (-1, NEW):
            with patch.object(self.engine, "_inspect", side_effect=[observed(MemorySwap=0), observed(Memory=NEW, MemorySwap=swap)]), \
                 patch.object(self.engine, "_request") as api:
                self.assertEqual(self.engine.update_resources(CID, memory_bytes=NEW, memory_swap_bytes=swap)["memory_swap_bytes"], swap)
                api.assert_called_once_with("POST", f"/containers/{CID}/update", (200,),
                                            payload={"Memory": NEW, "MemorySwap": swap})

    def test_preserves_unlimited_swap_explicitly_on_wire(self):
        with patch.object(self.engine, "_inspect", side_effect=[observed(MemorySwap=-1), observed(Memory=NEW, MemorySwap=-1)]), \
             patch.object(self.engine, "_request") as api:
            self.engine.update_resources(CID, memory_bytes=NEW)
            api.assert_called_once_with("POST", f"/containers/{CID}/update", (200,),
                                        payload={"Memory": NEW, "MemorySwap": -1})

    def test_failed_runtime_is_not_success_even_with_desired_config(self):
        with patch.object(self.engine, "_inspect", side_effect=[observed(), observed(Memory=NEW)]) as inspect, \
             patch.object(self.engine, "_request", side_effect=DockerError("backend")) as api:
            with self.assertRaisesRegex(DockerError, "requested configuration observed"):
                self.engine.update_resources(CID, memory_bytes=NEW)
            api.assert_called_once()
            self.assertEqual(inspect.call_count, 2)
