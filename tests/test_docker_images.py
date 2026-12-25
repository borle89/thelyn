import base64
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from homelab_commander import docker_images
from homelab_commander.docker import DockerError
from homelab_commander.docker_images import pull_image


class ImageTest(unittest.TestCase):
    def test_exact_tag_and_digest_pull_then_readback(self):
        digest = "sha256:" + "a" * 64
        for ref, key in (("alpine:3", "RepoTags"), ("alpine@" + digest, "RepoDigests")):
            with self.subTest(ref=ref):
                client = MagicMock()
                factory = client.connection
                client._request.return_value = {"Id": digest, key: [ref]}
                response = factory.return_value.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.read1.side_effect = io.BytesIO(b'{"status":"done"}\n').read1
                self.assertEqual(pull_image(client, ref)["image_id"], digest)
            method, query_path = factory.return_value.request.call_args.args
            self.assertEqual(method, "POST")
            self.assertIn("fromImage=", query_path)
            if key == "RepoTags":
                self.assertIn("tag=3", query_path)
            else:
                self.assertNotIn("&tag=", query_path)

    def test_digest_pull_accepts_both_local_docker_identity_formats(self):
        manifest = "sha256:" + "a" * 64
        ref = "registry.example/commander@" + manifest
        for local in (manifest, "sha256:" + "b" * 64):
            with self.subTest(local=local):
                client = MagicMock()
                client._request.return_value = {"Id": local, "RepoDigests": [ref]}
                with patch.object(docker_images, "_pull_stream") as streamed:
                    result = pull_image(client, ref)
                self.assertEqual(result, {"reference": ref, "image_id": local})
                streamed.assert_called_once()
                self.assertEqual(streamed.call_args.args[1], {"fromImage": ref})
        client = MagicMock()
        client._request.return_value = {"Id": manifest, "RepoDigests": ["registry.example/commander@sha256:" + "c"*64]}
        with patch.object(docker_images, "_pull_stream"):
            with self.assertRaises(DockerError):
                pull_image(client, ref)

    def test_implicit_all_tags_invalid_and_stream_errors_are_not_success(self):
        client = MagicMock()
        factory = client.connection
        with self.assertRaises(DockerError):
            pull_image(client, "alpine")
        factory.assert_not_called()
        response = factory.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read1.side_effect = io.BytesIO(b'{"error":"fixture-private-details"}\n').read1
        with self.assertRaisesRegex(DockerError, "^Docker reported an image pull error$"):
            pull_image(client, "alpine:3")
        client._request.assert_not_called()


class EngineMaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.image = "sha256:" + "a" * 64
        self.network = "b" * 64

    def test_engine_info_returns_only_diagnostics(self):
        self.client._request.side_effect = [
            {"Version": "1.2", "BuildSecret": "not-returned"},
            {"Containers": 2, "RegistryConfig": {"token": "not-returned"}},
        ]
        result = docker_images.engine_info(self.client)
        self.assertEqual(result["version"]["Version"], "1.2")
        self.assertEqual(result["usage"]["Containers"], 2)
        self.assertNotIn("not-returned", str(result))

    def test_image_removal_never_forces_or_prunes(self):
        self.client._request.side_effect = [{"Id": self.image}, None, []]
        self.assertTrue(docker_images.remove_image(self.client, self.image)["removed"])
        self.assertEqual(self.client._request.call_args_list[1].args,
                         ("DELETE", f"/images/{self.image}?force=false&noprune=true", (200,)))

    def test_network_uses_exact_id_and_checks_readback(self):
        self.client.inspect_network.return_value = {"id": self.network, "container_ids": []}
        self.client.networks.return_value = [{"Id": self.network}]
        with self.assertRaisesRegex(DockerError, "not confirmed"):
            docker_images.remove_network(self.client, self.network)
        self.client._request.assert_called_once_with("DELETE", f"/networks/{self.network}", (204,), decode=False)

    def test_network_or_volume_with_attached_container_is_not_deleted(self):
        self.client.inspect_network.return_value = {"id": self.network, "container_ids": ["c" * 64]}
        self.client.inspect_volume.return_value = {"container_ids": ["c" * 64]}
        with self.assertRaises(DockerError):
            docker_images.remove_network(self.client, self.network)
        with self.assertRaises(DockerError):
            docker_images.remove_volume(self.client, "fixture")
        self.client._request.assert_not_called()

    def test_volume_removal_never_forces(self):
        self.client.inspect_volume.return_value = {"container_ids": []}
        self.client.volumes.return_value = []
        self.assertTrue(docker_images.remove_volume(self.client, "fixture")["removed"])
        self.client._request.assert_called_once_with("DELETE", "/volumes/fixture?force=false", (204,), decode=False)

    def test_tag_readback_checks_image_identity(self):
        self.client._request.side_effect = [{"Id": self.image}, None, {"Id": self.image}]
        result = docker_images.tag_image(self.client, self.image, "alpine:3")
        self.assertEqual(result["reference"], "docker.io/library/alpine:3")
        self.assertIn("/tag?repo=docker.io%2Flibrary%2Falpine&tag=3", self.client._request.call_args_list[1].args[1])


class RegistryAuthTest(unittest.TestCase):
    def test_auth_is_supplied_for_exact_host_only(self):
        fixture = {"registry.example:5000": {"username": "ci", "credential_ref": "ci-package"}}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as file:
            json.dump(fixture, file)
            file.flush()
            with patch.dict(os.environ, {"HOMELAB_COMMANDER_DOCKER_REGISTRIES_CONFIG": file.name}), \
                    patch.object(docker_images, "resolve_token", return_value="fixture-secret") as resolve:
                self.assertIsNone(docker_images._registry_header("other.example"))
                self.assertIsNone(docker_images._registry_header("registry.example"))
                header = docker_images._registry_header("registry.example:5000")
            resolve.assert_called_once_with("ci-package")
        self.assertEqual(json.loads(base64.urlsafe_b64decode(header)),
                         {"username": "ci", "password": "fixture-secret", "serveraddress": "registry.example:5000"})

    def test_header_is_set_on_pull_request_only(self):
        client = MagicMock()
        response = client.connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read1.side_effect = [b'{"status":"done"}\n', b'']
        docker_images._pull_stream(client, {"fromImage": "registry.example/project"}, "fixture")
        client.connection.return_value.request.assert_called_once_with(
            "POST", "/images/create?fromImage=registry.example%2Fproject", headers={"X-Registry-Auth": "fixture"})
