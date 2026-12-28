import base64
import json
import unittest
from unittest.mock import patch

from homelab_commander import host_client, remote_compose
from homelab_commander.docker import DockerError


DIR = '/tmp/commander-compose.ABC123def4'


def native(output=''):
    return {'status': 'exited', 'exit_code': 0, 'signal': None, 'failure': None,
            'stdout_base64': base64.b64encode(output.encode()).decode(), 'stderr_base64': '',
            'stdout_truncated': False, 'stderr_truncated': False}


class StagingTests(unittest.TestCase):
    def test_agent_stage_and_failure_cleanup(self):
        for fail in (False, True):
            calls = []
            def gateway(identity, request):
                calls.append((identity, request))
                if request['operation'] == 'host_exec':
                    return native(DIR + '\n' if request['argv'][0] == 'mktemp' else '')
                data = base64.b64decode(request['content_base64'])
                self.assertEqual(json.loads(data), {'secret': 'private'})
                return {'status': 'error', 'code': 'permission_denied'} if fail else {'status': 'ok', 'bytes': len(data)}
            with self.subTest(fail=fail), patch.object(host_client, '_resolve_outbound', return_value='id'), patch.object(host_client, '_gateway_call', side_effect=gateway), patch.object(host_client, '_exchange', side_effect=AssertionError('SSH fallback')):
                if fail:
                    with self.assertRaises(DockerError):
                        with remote_compose.staged_override({'host': 'agent:box'}, {'secret': 'private'}):
                            self.fail('unexpected yield')
                else:
                    with remote_compose.staged_override({'host': 'agent:box'}, {'secret': 'private'}) as path:
                        self.assertEqual(path, DIR + '/override.json')
                self.assertEqual([r['operation'] for _, r in calls], ['host_exec', 'file_create_guarded', 'host_exec'])
                self.assertTrue(all(i == 'id' for i, _ in calls))
                self.assertEqual(calls[-1][1]['argv'], ['rm', '-rf', '--', DIR])
                self.assertNotIn('private', repr([r.get('argv') for _, r in calls]))

    def test_ssh_stage_and_body_failure_cleanup(self):
        calls = []
        def exchange(argv, data, **kwargs):
            calls.append((argv, data))
            if data:
                request = json.loads(data)
                self.assertEqual(request['operation'], 'file_create_guarded')
                content = base64.b64decode(request['content_base64'])
                return {'status': 'ok', 'bytes': len(content)}
            output = DIR + '\n' if len(calls) == 1 else ''
            return (output + '\n__COMMANDER_GUEST_EXIT__=0\n').encode()
        with patch.object(host_client, '_managed_profiles', return_value={'box': {}}), patch.object(host_client, '_managed_argv', side_effect=lambda alias, profile, command: [alias, command]), patch.object(host_client, '_exchange', side_effect=exchange), patch.object(host_client, '_resolve_outbound', side_effect=AssertionError('Agent fallback')):
            with self.assertRaisesRegex(RuntimeError, 'body'):
                with remote_compose.staged_override({'host': 'ssh:box'}, {'secret': 'private'}) as path:
                    self.assertEqual(path, DIR + '/override.json')
                    raise RuntimeError('body')
        self.assertEqual(len(calls), 3)
        self.assertIn(DIR, calls[-1][0][1])
        self.assertTrue(all('private' not in repr(argv) for argv, _ in calls))

    def test_agent_identity_change_fails_before_transfer(self):
        calls = []
        def gateway(identity, request):
            calls.append(request)
            return native(DIR + '\n')
        with patch.object(host_client, '_resolve_outbound', side_effect=['first', 'second']), patch.object(host_client, '_gateway_call', side_effect=gateway):
            with self.assertRaises(DockerError):
                with remote_compose.staged_override({'host': 'agent:box'}, {}):
                    pass
        self.assertEqual([r['operation'] for r in calls], ['host_exec', 'host_exec'])
        self.assertEqual(calls[-1]['argv'], ['rm', '-rf', '--', DIR])
        self.assertIsNone(host_client._file_expected_target.get())
