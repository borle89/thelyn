import unittest
from unittest.mock import patch, call
from homelab_commander.docker import Docker, DockerError


NID = "a" * 64
OTHER = "b" * 64
ROW = {"Name": "fixture", "Id": NID}
INFO = {**ROW, "Driver": "bridge", "Scope": "local", "Internal": True, "Containers": {}}


class DockerNetworkCreateTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_create_and_exact_readback(self):
        with patch.object(self.engine, "_request", side_effect=[[], {"Id": NID}, INFO, [ROW]]) as api:
            self.assertEqual(self.engine.create_network("fixture", True), {
                "id": NID, "name": "fixture", "driver": "bridge", "scope": "local",
                "internal": True, "created": True})
        self.assertEqual(api.call_args_list, [
            call("GET", "/networks", (200,)), call("POST", "/networks/create", (201,),
                  payload={"Name": "fixture", "Driver": "bridge", "Internal": True}),
            call("GET", f"/networks/{NID}", (200,)), call("GET", "/networks", (200,))])

    def test_idempotent_reuse_and_mismatch_never_write(self):
        for flag, exact in ((True, True), (False, False)):
            with patch.object(self.engine, "_request", side_effect=[[ROW], INFO, [ROW]]) as api:
                if exact:
                    self.assertFalse(self.engine.create_network("fixture", flag)["created"])
                else:
                    with self.assertRaises(DockerError):
                        self.engine.create_network("fixture", flag)
                self.assertTrue(all(c.args[0] == "GET" for c in api.call_args_list))

    def test_duplicate_after_create_is_not_deleted_or_retried(self):
        duplicate = {**ROW, "Id": OTHER}
        with patch.object(self.engine, "_request", side_effect=[[], {"Id": NID}, INFO, [ROW, duplicate]]) as api:
            with self.assertRaisesRegex(DockerError, "created but configuration not confirmed"):
                self.engine.create_network("fixture", True)
        self.assertEqual([c.args[0] for c in api.call_args_list], ["GET", "POST", "GET", "GET"])
