import unittest
from unittest.mock import patch, call
from homelab_commander.docker import Docker, DockerError


CID = "a" * 64


def view(name):
    return {"id": CID, "names": [name]}


class DockerRenameTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_exact_id_write_and_readback_both_directions(self):
        for old, new in (("before", "after"), ("after", "before")):
            with patch.object(self.engine, "inspect", side_effect=[view(old), view(new)]) as inspect, \
                 patch.object(self.engine, "_request") as request:
                self.assertEqual(self.engine.rename(CID, old, new), {"id": CID, "previous_name": old,
                                 "name": new, "changed": True})
                self.assertEqual(inspect.call_args_list, [call(CID), call(CID)])
                request.assert_called_once_with("POST", f"/containers/{CID}/rename?name={new}", (204,), decode=False)

    def test_noop_mismatch_and_untrusted_arguments_do_not_write(self):
        with patch.object(self.engine, "inspect", return_value=view("actual")), \
             patch.object(self.engine, "_request") as request:
            self.assertFalse(self.engine.rename(CID, "actual", "actual")["changed"])
            for arguments in ((CID, "wrong", "new"), ("partial", "actual", "new"),
                              (CID, "actual", "new&query=bad")):
                with self.assertRaises(DockerError):
                    self.engine.rename(*arguments)
            request.assert_not_called()

    def test_readback_mismatch_is_not_retried(self):
        with patch.object(self.engine, "inspect", return_value=view("old")), \
             patch.object(self.engine, "_request") as request:
            with self.assertRaisesRegex(DockerError, "not confirmed"):
                self.engine.rename(CID, "old", "new")
            self.assertEqual(request.call_count, 1)
