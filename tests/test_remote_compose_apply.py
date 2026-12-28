import base64
import json
import shlex
import unittest
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.compose import Compose
from homelab_commander.docker import DockerError
from homelab_commander.targets import target_context

DIR = '/tmp/commander-compose.ABC123def4'
OLD = 'sha256:' + 'a' * 64
NEW = 'sha256:' + 'b' * 64


class RemoteApplyTests(unittest.TestCase):
    def test_apply_and_rollback_on_each_transport(self):
        for kind in ('ssh', 'agent'):
            for rollback in (False, True):
                with self.subTest(kind=kind, rollback=rollback):
                    commands, overrides = [], []
                    def command(argv):
                        commands.append(argv)
                        if argv[0] == 'mktemp':
                            return DIR + '\n', 0
                        if argv[0] == 'docker' and 'config' in argv:
                            return json.dumps({'services': {'web': {}}}), 0
                        if argv[0] == 'docker' and 'up' in argv and rollback and argv[-1] == 'always':
                            return '', 1
                        return '', 0
                    def gateway(identity, request):
                        self.assertEqual(identity, 'agent-id')
                        if request['operation'] == 'file_create_guarded':
                            content = base64.b64decode(request['content_base64'])
                            overrides.append(json.loads(content))
                            return {'status': 'ok', 'bytes': len(content)}
                        output, code = command(request['argv'])
                        return {'status': 'exited', 'exit_code': code, 'signal': None, 'failure': None,
                                'stdout_base64': base64.b64encode(output.encode()).decode(), 'stderr_base64': '',
                                'stdout_truncated': False, 'stderr_truncated': False}
                    def exchange(argv, data, **kwargs):
                        if data:
                            request = json.loads(data)
                            content = base64.b64decode(request['content_base64'])
                            overrides.append(json.loads(content))
                            return {'status': 'ok', 'bytes': len(content)}
                        parts = shlex.split(argv[1])
                        output, code = command(parts[4:])
                        return (output + '\n__COMMANDER_GUEST_EXIT__=' + str(code) + '\n').encode()
                    target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                              'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
                    images = [{'web': OLD}, {'web': OLD if rollback else NEW}]
                    with target_context('docker', target), patch.object(host_client, '_resolve_outbound', return_value='agent-id'), patch.object(host_client, '_gateway_call', side_effect=gateway if kind == 'agent' else AssertionError('agent fallback')), patch.object(host_client, '_managed_profiles', return_value={'box': {}}), patch.object(host_client, '_managed_argv', side_effect=lambda alias, profile, cmd: [alias, cmd]), patch.object(host_client, '_exchange', side_effect=exchange if kind == 'ssh' else AssertionError('ssh fallback')), patch.object(Compose, '_running_images', side_effect=images):
                        result = Compose(None).apply_stack({'web': 'web:new'}, refresh=True)
                    self.assertEqual(result['outcome'], 'rolled_back' if rollback else 'applied')
                    self.assertEqual(overrides[0], {'services': {'web': {'image': 'docker.io/library/web:new'}}})
                    if rollback:
                        self.assertEqual(overrides[1], {'services': {'web': {'image': OLD}}})
                    up = [c for c in commands if c[0] == 'docker' and 'up' in c]
                    self.assertEqual([c[-1] for c in up], ['always', 'never'] if rollback else ['always'])
                    for c in up:
                        self.assertEqual(c[:8], ['docker', '--host', 'unix:///run/custom.sock', 'compose', '--project-name', 'example', '--file', '/srv/compose.yml'])
                        self.assertEqual(c[8:10], ['--file', DIR + '/override.json'])
                    self.assertEqual(sum(c[0] == 'rm' for c in commands), len(up))

    def test_failed_readback_triggers_rollback_and_unverified_rollback_fails(self):
        target = {'host': 'ssh:box', 'remote_socket': '/run/custom.sock',
                  'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
        from contextlib import contextmanager
        staged = []
        @contextmanager
        def stage(target, override):
            staged.append(override)
            yield DIR + '/override.json'
        for restored in (True, False):
            staged.clear()
            observations = [{'web': OLD}, {}, {'web': OLD if restored else NEW}]
            with self.subTest(restored=restored), target_context('docker', target), patch(
                    'homelab_commander.remote_compose.staged_override', side_effect=stage), patch.object(
                    Compose, '_run_compose', return_value=b'{"services":{"web":{}}}'), patch.object(
                    Compose, '_running_images', side_effect=observations):
                compose = Compose(None)
                if restored:
                    self.assertEqual(compose.apply_stack({'web': 'web:new'})['outcome'], 'rolled_back')
                else:
                    with self.assertRaisesRegex(DockerError, 'rollback could not be verified'):
                        compose.apply_stack({'web': 'web:new'})
                self.assertEqual(staged[-1], {'services': {'web': {'image': OLD}}})

    def test_remote_up_flags_are_exact(self):
        target = {'host': 'ssh:box', 'remote_socket': '/run/custom.sock',
                  'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
        with target_context('docker', target), patch.object(host_client, 'host_exec') as execute:
            compose = Compose(None)
            with self.assertRaises(DockerError):
                compose._run_compose(compose._lifecycle_command(), ['up', '--detach'])
            execute.assert_not_called()
