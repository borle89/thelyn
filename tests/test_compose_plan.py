import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from homelab_commander.compose import Compose
from homelab_commander.compose_plan import ENV, service_config_plan
from homelab_commander.docker import DockerError

A = "a" * 64
DESIRED = {"name": "fixture", "services": {"web": {"image": "example:2", "scale": 2,
                                                  "environment": {"private": "do-not-return"}}}}


class ComposePlanTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.compose = Compose(self.engine, "fixture")
        self.engine._inspect.return_value = ({"id": A}, {"Config": {"Image": "example:1", "Env": ["secret"]}})

    def test_exact_diff_is_read_only_and_redacted(self):
        with patch("homelab_commander.compose_plan._read_projection", return_value=DESIRED), \
             patch.object(self.compose, "_inventory", return_value={"web": {A}}):
            result = service_config_plan(self.compose, "web")
        self.assertEqual(result, {"service": "web", "observed_replicas": 1, "desired_replicas": 2,
                                  "replica_count_matches": False, "containers": [{"id": A,
                                  "image_reference_matches": False}],
                                  "compared_fields": ["image_reference", "replica_count"]})
        self.engine._inspect.assert_called_once_with(A)
        self.engine._request.assert_not_called()

    def test_plan_refuses_wrong_project_and_changed_membership(self):
        with patch("homelab_commander.compose_plan._read_projection", return_value={**DESIRED, "name": "other"}):
            with self.assertRaises(DockerError):
                service_config_plan(self.compose, "web")
        self.engine._inspect.assert_not_called()
        with patch("homelab_commander.compose_plan._read_projection", return_value=DESIRED), \
             patch.object(self.compose, "_inventory", side_effect=[{"web": {A}}, {}]):
            with self.assertRaisesRegex(DockerError, "membership changed"):
                service_config_plan(self.compose, "web")

    def test_does_not_follow_symlink_to_input(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target.json"
            target.write_text("{}")
            link = Path(directory) / "link.json"
            link.symlink_to(target)
            with patch.dict(os.environ, {ENV: str(link)}):
                with self.assertRaisesRegex(DockerError, "unavailable"):
                    service_config_plan(self.compose, "web")
        self.engine._inspect.assert_not_called()
