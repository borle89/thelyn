import unittest
from unittest.mock import Mock, call

from homelab_commander.compose import Compose, ONEOFF, PROJECT, SERVICE
from homelab_commander.docker import DockerError

FIRST, SECOND, OTHER = (c * 64 for c in "abc")


def row(cid, service, *, project="fixture", oneoff="False"):
    return {"Id": cid, "Labels": {PROJECT: project, SERVICE: service, ONEOFF: oneoff,
                                 "fixture": "not returned"}}


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.compose = Compose(self.engine, "fixture")
        self.rows = [row(FIRST, "web"), row(SECOND, "web"), row(OTHER, "db", project="other"),
                     row(OTHER, "manual", oneoff="True")]

    def test_list_excludes_other_projects_and_oneoffs(self):
        self.engine._request.return_value = self.rows
        self.assertEqual(self.compose.list_services(), [{"service": "web", "containers": 2}])

    def test_exact_service_restarts_only_its_ids(self):
        self.engine._request.side_effect = [self.rows, None, None, self.rows]
        self.engine.inspect.return_value = {"running": True}
        self.assertEqual(self.compose.restart_service("web"),
                         {"service": "web", "containers": 2, "running": True})
        self.assertEqual(self.engine._request.call_args_list[1:3], [
            call("POST", f"/containers/{FIRST}/restart?t=10", (204,), decode=False),
            call("POST", f"/containers/{SECOND}/restart?t=10", (204,), decode=False),
        ])

    def test_unavailable_or_malformed_service_never_restarts(self):
        self.engine._request.return_value = self.rows
        with self.assertRaises(DockerError):
            self.compose.restart_service("../web")
        self.engine._request.assert_not_called()
        with self.assertRaises(DockerError):
            self.compose.restart_service("db")
        self.engine._request.assert_called_once()

    def test_partial_result_does_not_retry(self):
        self.engine._request.side_effect = [self.rows, None, DockerError("backend")]
        with self.assertRaisesRegex(DockerError, "outcome not confirmed"):
            self.compose.restart_service("web")
        self.assertEqual(self.engine._request.call_count, 3)
