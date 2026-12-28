import json
import unittest
from unittest.mock import patch

from homelab_commander.compose import Compose, PROJECT, SERVICE, ONEOFF
from homelab_commander.docker import Docker, DockerError
from homelab_commander.targets import target_context

CID = 'a' * 64


class RemoteLifecycle(unittest.TestCase):
    def test_engine_lifecycle_and_down_are_routed_and_read_back(self):
        for kind, transport in (('ssh', 'managed-ssh'), ('agent', 'outbound-agent')):
            with self.subTest(kind=kind):
                target = {'host': kind + ':box', 'remote_socket': '/run/custom.sock',
                          'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
                state = {'running': False, 'present': True}
                calls = []
                def execute(alias, argv, **kwargs):
                    calls.append((alias, argv, kwargs['transport']))
                    if argv[0] == 'docker':
                        self.assertEqual(argv, ['docker', '--host', 'unix:///run/custom.sock', 'compose',
                                                '--project-name', 'example', '--file', '/srv/compose.yml', 'down'])
                        state['present'] = False
                        output = ''
                    else:
                        path = argv[4]
                        if argv[-1] == 'POST':
                            state['running'] = not path.endswith('/stop')
                            output = json.dumps({'status': 204, 'body': ''})
                        elif path.startswith('/containers/json?'):
                            records = ([{'Id': CID, 'State': 'running' if state['running'] else 'exited',
                                         'Labels': {PROJECT: 'example', SERVICE: 'web', ONEOFF: 'False'}}]
                                       if state['present'] else [])
                            output = json.dumps({'status': 200, 'body': json.dumps(records)})
                        else:
                            data = {'Id': CID, 'Name': '/web', 'State': {'Running': state['running'],
                                    'Status': 'running' if state['running'] else 'exited'}}
                            output = json.dumps({'status': 200, 'body': json.dumps(data)})
                    return {'exit_code': 0, 'stdout_truncated': False, 'stdout': output}
                with target_context('docker', target), patch('homelab_commander.host_client.host_exec', side_effect=execute):
                    compose = Compose(Docker())
                    self.assertEqual(compose.change_service_running('web', 'start')['changed'], 1)
                    self.assertTrue(compose.restart_service('web')['running'])
                    self.assertEqual(compose.change_service_running('web', 'stop')['changed'], 1)
                    self.assertEqual(compose.remove_stack()['outcome'], 'removed')
                    with self.assertRaises(DockerError):
                        compose._run_compose(compose._lifecycle_command(), ['down', '--volumes'])
                self.assertTrue(all(call[2] == transport for call in calls))
                self.assertTrue(any('/restart?t=10' in call[1][-2] for call in calls if call[1][-1] == 'POST'))

    def test_down_requires_empty_readback(self):
        target = {'host': 'ssh:box', 'remote_socket': '/run/docker.sock',
                  'compose_project': 'example', 'compose_file': '/srv/compose.yml'}
        with target_context('docker', target), patch('homelab_commander.remote_compose.run', return_value=''), patch.object(Compose, '_service_records', return_value={'web': {CID: 'running'}}):
            with self.assertRaisesRegex(DockerError, 'not confirmed'):
                Compose(Docker()).remove_stack()
