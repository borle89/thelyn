import unittest
from unittest.mock import Mock
from homelab_commander.compose import Compose, PROJECT, SERVICE, ONEOFF
from homelab_commander.docker import DockerError


def row(cid, state, *, project="fixture", service="web", oneoff="False"):
    return {"Id": cid * 64, "State": state, "Labels": {PROJECT: project, SERVICE: service,
            ONEOFF: oneoff, "fixture-secret": "not-returned"}, "Status": "fixture secret"}


class ServiceDetailTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.compose = Compose(self.engine, "fixture")

    def test_only_selected_project_and_service_snapshot(self):
        self.engine._request.return_value = [row("a", "running"), row("b", "exited"),
                                             row("c", "running", project="other"),
                                             row("d", "running", service="db"),
                                             row("e", "running", oneoff="True")]
        self.assertEqual(self.compose.service_detail("web"), {"service": "web", "replicas": 2,
                         "running": 1, "containers": [{"id": "a" * 64, "state": "running"},
                                                       {"id": "b" * 64, "state": "exited"}]})
        self.assertEqual(self.engine._request.call_count, 1)
        self.assertEqual(self.engine._request.call_args.args[0], "GET")

    def test_bad_state_is_not_forwarded_and_missing_service_errors(self):
        self.engine._request.return_value = [row("a", "fixture secret")]
        self.assertEqual(self.compose.service_detail("web")["containers"][0]["state"], "unknown")
        with self.assertRaises(DockerError):
            self.compose.service_detail("db")

    def test_bad_service_does_not_contact_docker(self):
        with self.assertRaises(DockerError):
            self.compose.service_detail("../web")
        self.engine._request.assert_not_called()
