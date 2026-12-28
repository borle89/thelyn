import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from homelab_commander.docker import DOCKER_TARGETS_ENV, DockerError, read_docker_targets
from homelab_commander.server import configured_registry


class RemoteComposeTargets(unittest.TestCase):
    def test_registration_validation_and_routing(self):
        configs = {
            'api': {'socket': '/local.sock', 'compose_project': 'local'},
            'ssh': {'host': 'ssh:box', 'remote_socket': '/run/one.sock', 'compose_project': 'one', 'compose_file': '/srv/one.yml'},
            'agent': {'host': 'agent:box', 'remote_socket': '/run/two.sock', 'compose_project': 'two', 'compose_file': '/srv/two.yml'},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'targets.json'
            path.write_text(json.dumps(configs))
            env = {DOCKER_TARGETS_ENV: str(path)}
            self.assertEqual(read_docker_targets(env), configs)
            registry = configured_registry(env)
            tool = registry['compose_stack_status']
            self.assertEqual(tool.input_schema['properties']['target']['enum'], ['agent', 'api', 'ssh'])
            for remote in ('ssh', 'agent'):
                self.assertIn(remote, registry['compose_apply_stack'].input_schema['properties']['target']['enum'])
            calls = []
            def execute(alias, argv, **kwargs):
                calls.append((alias, argv, kwargs['transport']))
                output = json.dumps({'services': {'web': {}}}) if argv[0] == 'docker' else json.dumps({'status': 200, 'body': '[]'})
                return {'exit_code': 0, 'stdout': output, 'stdout_truncated': False}
            with patch('homelab_commander.host_client.host_exec', side_effect=execute):
                for name in ('ssh', 'agent'):
                    result = json.loads(tool.handler({'target': name}))
                    self.assertEqual(result['not_deployed'], ['web'])
            self.assertEqual([x[2] for x in calls], ['managed-ssh', 'managed-ssh', 'outbound-agent', 'outbound-agent'])
            self.assertIn('/run/one.sock', calls[1][1])
            self.assertIn('/run/two.sock', calls[3][1])
            for change in ({'host': 'box'}, {'remote_socket': 'relative'}, {'compose_file': 'relative'}, {'url': 'https://example.com'}, {'compose_project': 'Invalid'}):
                bad = dict(configs['ssh'], **change)
                path.write_text(json.dumps({'bad': bad}))
                with self.assertRaises(DockerError):
                    read_docker_targets(env)

    def test_truncated_output_fails_closed(self):
        from homelab_commander.remote_compose import run
        with patch('homelab_commander.host_client.host_exec', return_value={'exit_code': 0, 'stdout_truncated': True}):
            with self.assertRaises(DockerError):
                run({'host': 'ssh:box'}, ['docker'])

    def test_service_hash_uses_each_explicit_route_and_rejects_mutation(self):
        from homelab_commander.compose import Compose
        from homelab_commander.compose_update import _hash
        from homelab_commander.targets import target_context

        for kind, transport in (('ssh', 'managed-ssh'), ('agent', 'outbound-agent')):
            target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                      'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
            result = {'exit_code': 0, 'stdout_truncated': False, 'stdout': 'web ' + 'a' * 64 + '\n'}
            with self.subTest(kind=kind), target_context('docker', target), patch(
                    'homelab_commander.host_client.host_exec', return_value=result) as execute:
                compose = Compose(None)
                command = compose._lifecycle_command()
                self.assertEqual(_hash(compose, command, 'web'), 'a' * 64)
                self.assertEqual(execute.call_args.args, ('box', [*command, 'config', '--hash', 'web']))
                self.assertEqual(execute.call_args.kwargs['transport'], transport)
                with self.assertRaises(DockerError):
                    compose._run_compose(command, ['up', 'web'])
                with self.assertRaises(DockerError):
                    compose._run_compose(command, ['config', '--hash', '../bad'], capture=True)
                execute.return_value = {**result, 'stdout': 'web invalid\n'}
                with self.assertRaises(DockerError):
                    _hash(compose, command, 'web')

    def test_running_images_use_selected_remote_engine(self):
        from homelab_commander.compose import Compose, PROJECT, SERVICE, ONEOFF
        from homelab_commander.docker import Docker
        from homelab_commander.targets import target_context

        cid = 'a' * 64
        image = 'sha256:' + 'b' * 64
        for kind, transport in (('ssh', 'managed-ssh'), ('agent', 'outbound-agent')):
            calls = []
            def execute(alias, argv, **kwargs):
                calls.append((alias, argv, kwargs['transport']))
                if '/containers/json?' in argv[-1]:
                    body = [{'Id': cid, 'State': 'running', 'Labels': {
                        PROJECT: 'example', SERVICE: 'web', ONEOFF: 'False'}}]
                else:
                    body = {'Id': cid, 'Name': '/web', 'Image': image,
                            'State': {'Running': True, 'Status': 'running'}}
                return {'exit_code': 0, 'stdout_truncated': False,
                        'stdout': json.dumps({'status': 200, 'body': json.dumps(body)})}
            target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                      'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
            with self.subTest(kind=kind), target_context('docker', target), patch(
                    'homelab_commander.host_client.host_exec', side_effect=execute):
                docker = Docker()
                self.assertEqual(Compose(docker)._running_images(), {'web': image})
                self.assertEqual([call[2] for call in calls], [transport, transport])
                self.assertTrue(all(call[1][-2] == '/run/custom.sock' for call in calls))
                self.assertEqual(calls[-1][1][-1], '/containers/' + cid + '/json')
                with self.assertRaises(DockerError):
                    docker._request('POST', '/containers/' + cid + '/delete', (204,))
                with self.assertRaises(DockerError):
                    docker._request('GET', '/containers/web/json', (200,))
