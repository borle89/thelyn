import unittest
from unittest.mock import patch, call
from homelab_commander.docker import Docker, DockerError


CID = "a" * 64


def view(state, running=True):
    return {"id": CID, "state": state, "running": running}


class DockerPauseTests(unittest.TestCase):
    def setUp(self):
        self.engine = Docker("/tmp/docker-test.sock")

    def test_exact_id_write_and_readback_both_directions(self):
        for verb, before, after in (("pause", "running", "paused"), ("unpause", "paused", "running")):
            with patch.object(self.engine, "inspect", side_effect=[view(before), view(after)]) as inspect, \
                 patch.object(self.engine, "_request") as request:
                self.assertEqual(getattr(self.engine, verb)("fixture"), view(after))
                self.assertEqual(inspect.call_args_list, [call("fixture"), call(CID)])
                request.assert_called_once_with("POST", f"/containers/{CID}/{verb}", (204,), decode=False)

    def test_noop_and_inactive_do_not_write(self):
        with patch.object(self.engine, "inspect", side_effect=[view("paused"), view("exited", False)]), \
             patch.object(self.engine, "_request") as request:
            self.assertEqual(self.engine.pause("fixture"), view("paused"))
            with self.assertRaises(DockerError):
                self.engine.unpause("fixture")
            request.assert_not_called()

    def test_wrong_readback_reported_without_second_mutation(self):
        with patch.object(self.engine, "inspect", side_effect=[view("running"), view("running")]), \
             patch.object(self.engine, "_request") as request:
            with self.assertRaisesRegex(DockerError, "not confirmed"):
                self.engine.pause("fixture")
            self.assertEqual(request.call_count, 1)
