import io
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homelab_commander.compose import Compose
from homelab_commander.compose_plan import ENV, _read_projection
from homelab_commander.docker import DOCKER_TARGETS_ENV, Docker, DockerError, read_docker_targets
from homelab_commander.docker_images import pull_image
from homelab_commander.targets import target_context


class DockerTargetsTest(unittest.TestCase):
    def test_many_named_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'targets.json'
            targets = {f'node-{i}': {'socket': f'/tmp/{i}.sock'} for i in range(300)}
            targets['remote'] = {'url': 'https://docker.example:2376', 'ca_file': '/ca.pem'}
            path.write_text(json.dumps(targets))
            self.assertEqual(read_docker_targets({DOCKER_TARGETS_ENV: str(path)}), targets)

    def test_invalid_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'targets.json'
            for cfg in ({'socket': 'relative'}, {'url': 'http://remote'},
                        {'url': 'https://remote/a'}, {'url': 'https://user@remote'},
                        {'url': 'https://remote', 'client_cert_file': '/client.pem'},
                        {'socket': '/target', 'url': 'https://remote'},
                        {'socket': '/target', 'compose_rendered': '/path'}):
                with self.subTest(cfg=cfg):
                    path.write_text(json.dumps({'target': cfg}))
                    with self.assertRaises(DockerError):
                        read_docker_targets({DOCKER_TARGETS_ENV: str(path)})
            path.write_text('{"same":{"socket":"/one"},"same":{"socket":"/two"}}')
            with self.assertRaises(DockerError):
                read_docker_targets({DOCKER_TARGETS_ENV: str(path)})

    def test_legacy_and_compose_target_do_not_mix(self):
        with tempfile.TemporaryDirectory() as tmp:
            projection = Path(tmp) / 'fresh.json'
            projection.write_text('{"name":"fresh"}')
            with patch.dict(os.environ, {'HOMELAB_COMMANDER_DOCKER_SOCKET': '/legacy.sock',
                                         'HOMELAB_COMMANDER_COMPOSE_PROJECT': 'legacy',
                                         ENV: str(projection)}):
                self.assertEqual(Docker().socket_path, '/legacy.sock')
                self.assertEqual(Compose(Docker()).project, 'legacy')
                with target_context('docker', {'socket': '/selected.sock'}):
                    self.assertEqual(Docker('/override.sock').socket_path, '/selected.sock')
                    with self.assertRaises(DockerError):
                        Compose(Docker(), 'legacy')
                    with self.assertRaises(DockerError):
                        _read_projection()
                with target_context('docker', {'socket': '/selected.sock', 'compose_project': 'fresh',
                                               'compose_rendered': str(projection)}):
                    self.assertEqual(Compose(Docker(), 'legacy').project, 'fresh')
                    self.assertEqual(_read_projection(), {'name': 'fresh'})

    def test_http_and_stream_share_target_for_pull_and_readback(self):
        cfg = {'url': 'https://docker.example:2376'}
        with (
            target_context('docker', cfg),
            patch('homelab_commander.docker.http.client.HTTPSConnection') as conn,
            patch('homelab_commander.docker.UnixHTTPConnection') as local,
        ):
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read1.side_effect = io.BytesIO(b'{"status":"done"}\n').read1
            response.read.return_value = json.dumps({
                'Id': 'sha256:' + 'a' * 64, 'RepoTags': ['docker.io/library/alpine:3'],
            }).encode()
            pull_image(Docker(), 'alpine:3')
            self.assertEqual([call.args for call in conn.call_args_list], [('docker.example',)] * 2)
            self.assertEqual([call.kwargs['timeout'] for call in conn.call_args_list], [30, 5])
            self.assertTrue(all(call.kwargs['port'] == 2376 for call in conn.call_args_list))
            self.assertTrue(all(call.kwargs['context'].verify_mode == ssl.CERT_REQUIRED
                                and call.kwargs['context'].check_hostname for call in conn.call_args_list))
            local.assert_not_called()


class DockerHostApiTests(unittest.TestCase):
    def test_inventory_and_probe_route_independently_for_local_and_remote(self):
        from homelab_commander.api_tools import docker_host_api_operations

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.json"
            path.write_text(json.dumps({
                "local": {"socket": "/tmp/local.sock"},
                "remote": {"url": "https://docker.example:2376"},
            }))
            operations = {op[0]: op for op in docker_host_api_operations(
                {DOCKER_TARGETS_ENV: str(path)})["read"]}
        with patch.object(Docker, "_request", autospec=True,
                          return_value={"ApiVersion": "1.50", "Version": "29", "Extra": "private"}) as req:
            self.assertEqual(operations["hosts"][2](), {"hosts": [
                {"target": "local", "transport": "unix"},
                {"target": "remote", "transport": "https"},
            ]})
            req.assert_not_called()
            _, _, probe, required, _, validate = operations["host_status"]
            self.assertIn("target", required)
            self.assertFalse(validate({}))
            self.assertFalse(validate({"target": "unknown"}))
            for name in ("local", "remote"):
                self.assertTrue(validate({"target": name}))
                self.assertEqual(probe(target=name), {"reachable": True, "ApiVersion": "1.50", "Version": "29"})
            self.assertEqual(req.call_args_list[0].args[0].socket_path, "/tmp/local.sock")
            self.assertEqual(req.call_args_list[1].args[0]._https, ("docker.example", 2376))
            self.assertTrue(all(c.args[1:] == ("GET", "/version", (200,)) for c in req.call_args_list))

    def test_legacy_and_unconfigured_docker(self):
        from homelab_commander.api_tools import docker_host_api_operations

        self.assertIsNone(docker_host_api_operations({}))
        operations = docker_host_api_operations({"HOMELAB_COMMANDER_DOCKER_SOCKET": "/tmp/legacy.sock"})
        probe = operations["read"][1]
        self.assertTrue(probe[-1]({}))
        with patch.object(Docker, "_request", return_value={"bogus": "not Docker"}):
            with self.assertRaisesRegex(DockerError, "Invalid Docker Engine"):
                probe[2]()
