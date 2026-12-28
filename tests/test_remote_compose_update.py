import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from homelab_commander.compose import Compose
from homelab_commander.docker import DockerError
from homelab_commander.remote_compose import pull_remote_image
from homelab_commander.targets import target_context
from test_tune_compose_update import (FixtureDocker, OLD_ID, OLD_2, OLD_IMAGE, NEW_IMAGE,
                                      TARGET, CONFIG_HASH)


class RemoteUpdateTests(unittest.TestCase):
    def test_update_and_stale_hash_on_each_transport(self):
        for kind in ('ssh', 'agent'):
            for stale in (False, True):
                with self.subTest(kind=kind, stale=stale):
                    target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                              'compose_project': 'lab', 'compose_file': '/srv/compose.yml'}
                    docker = FixtureDocker()
                    staged, commands = {}, []
                    @contextmanager
                    def stage(actual, value):
                        self.assertEqual(actual, target)
                        path = '/tmp/override' + str(len(staged))
                        staged[path] = value
                        yield path
                    def run(actual, argv):
                        self.assertEqual(actual, target)
                        commands.append(argv)
                        self.assertEqual(argv[:8], ['docker', '--host', 'unix:///run/custom.sock',
                                         'compose', '--project-name', 'lab', '--file', '/srv/compose.yml'])
                        if argv[-3:] == ['config', '--format', 'json']:
                            return json.dumps({'services': {'web': {}, 'db': {}}})
                        self.assertIn(argv[9], staged)
                        if argv[-3:] == ['config', '--hash', 'web']:
                            return 'web ' + ('0' * 64 if stale else CONFIG_HASH) + '\n'
                        self.assertEqual(staged[argv[9]], {'services': {'web': {'image': TARGET}}})
                        docker.replace_selected()
                        return ''
                    with target_context('docker', target), patch('homelab_commander.remote_compose.staged_override', side_effect=stage), patch('homelab_commander.remote_compose.run', side_effect=run), patch('homelab_commander.remote_compose.pull_remote_image', return_value={'reference': TARGET, 'image_id': NEW_IMAGE}) as pull:
                        compose = Compose(docker)
                        args = dict(project='lab', service='web', expected_containers=[OLD_ID, OLD_2], expected_image_id=OLD_IMAGE, reference=TARGET)
                        if stale:
                            with self.assertRaises(DockerError): compose.update_service(**args)
                            pull.assert_not_called()
                        else:
                            self.assertEqual(compose.update_service(**args)['outcome'], 'applied')
                            self.assertEqual(sum('up' in c for c in commands), 1)

    def test_remote_pull_uses_socket_and_verifies_digest(self):
        for kind in ('ssh', 'agent'):
            target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock'}
            @contextmanager
            def stage(actual, value):
                self.assertEqual(value, {'auth': 'secret-header'})
                yield '/tmp/private/auth'
            with self.subTest(kind=kind), patch('homelab_commander.remote_compose.staged_override', side_effect=stage), patch('homelab_commander.docker_images._registry_header', return_value='secret-header'), patch('homelab_commander.remote_compose.run', return_value='ok\n') as run, patch('homelab_commander.remote_compose.engine_list', return_value={'Id': NEW_IMAGE, 'RepoDigests': [TARGET]}) as inspect:
                self.assertEqual(pull_remote_image(target, TARGET)['image_id'], NEW_IMAGE)
                self.assertEqual(run.call_args.args[1][-3:], ['/run/custom.sock', TARGET, '/tmp/private/auth'])
                self.assertNotIn('secret-header', str(run.call_args))
                self.assertEqual(inspect.call_args.args[0], target)
                inspect.return_value['RepoDigests'] = []
                with self.assertRaises(DockerError): pull_remote_image(target, TARGET)

    def test_registered_update_binds_and_rechecks_route(self):
        import os
        import tempfile
        from pathlib import Path
        from homelab_commander.docker import DOCKER_TARGETS_ENV
        from homelab_commander.policy_resolver import configured_resolver
        from homelab_commander.server import Server, configured_registry
        for kind in ('ssh', 'agent'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'targets.json'
                config = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                          'compose_project': 'lab', 'compose_file': '/srv/compose.yml'}
                path.write_text(json.dumps({'remote': config}))
                env = {DOCKER_TARGETS_ENV: str(path)}
                route = 'host:box' if kind == 'ssh' else 'agent:identity'
                with patch.dict(os.environ, env), patch('homelab_commander.policy_resolver.structured_host_identity', return_value=route):
                    registry = configured_registry(env)
                    server = Server(None, registry=registry, local_tools=frozenset(registry))
                    binding = next(b for b in server.operation_bindings.values() if b.id == 'compose.compose_update_service')
                    params = {'target': 'remote', 'project': 'lab', 'service': 'web', 'expected_containers': [OLD_ID], 'expected_image_id': OLD_IMAGE, 'reference': TARGET}
                    resolver = configured_resolver()
                    resolved = resolver(binding, params)
                    self.assertTrue(resolved.target.startswith('remote-compose:' + route + '|'))
                    path.write_text(json.dumps({'remote': {**config, 'remote_socket': '/run/other.sock'}}))
                    from homelab_commander.policy_runtime import PolicyStateError
                    with self.assertRaises(PolicyStateError): resolver(binding, params)
