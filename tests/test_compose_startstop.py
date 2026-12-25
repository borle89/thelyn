import unittest
from unittest.mock import Mock, patch
from homelab_commander.compose import Compose
from homelab_commander.docker import DockerError

A, B = "a" * 64, "b" * 64


def view(cid, running):
    return {"id": cid, "running": running, "state": "running" if running else "exited"}


class ComposeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.compose = Compose(self.engine, "fixture")

    def test_exact_ids_both_directions_and_noop_replica(self):
        for action in ("start", "stop"):
            self.engine.reset_mock()
            desired = action == "start"
            self.engine.inspect.side_effect = [view(A, not desired), view(B, desired),
                                               view(A, desired), view(B, desired)]
            getattr(self.engine, action).return_value = view(A, desired)
            with patch.object(self.compose, "_inventory", return_value={"svc": {B, A}}):
                result = self.compose.change_service_running("svc", action)
            self.assertEqual(result, {"service": "svc", "containers": 2, "running": desired, "changed": 1})
            getattr(self.engine, action).assert_called_once_with(A)

    def test_membership_drift_stops_before_mutation(self):
        self.engine.inspect.return_value = view(A, False)
        with patch.object(self.compose, "_inventory", side_effect=[{"svc": {A}}, {"svc": {A, B}}]):
            with self.assertRaisesRegex(DockerError, "not confirmed"):
                self.compose.change_service_running("svc", "start")
        self.engine.start.assert_not_called()

    def test_failed_readback_without_a_second_write(self):
        self.engine.inspect.side_effect = [view(A, False), view(A, False)]
        self.engine.start.return_value = view(A, True)
        with patch.object(self.compose, "_inventory", return_value={"svc": {A}}):
            with self.assertRaisesRegex(DockerError, "not confirmed"):
                self.compose.change_service_running("svc", "start")
        self.engine.start.assert_called_once_with(A)
        self.engine.stop.assert_not_called()
