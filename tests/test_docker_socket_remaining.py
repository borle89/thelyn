"""Synthetic engine fixtures for socket-backed host mutations; no daemon is used."""
import json
import unittest
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.docker import DockerError
from homelab_commander.structured_host import docker_local_action

CID = 'a' * 64
NID = 'b' * 64


class SocketOperations(unittest.TestCase):
    def test_operations_on_independent_host_routes(self):
        for transport in ('managed-ssh', 'outbound-agent'):
            with self.subTest(transport=transport):
                calls = []
                state = {'container': True, 'volume': False, 'network': False, 'attached': False}
                def engine(request):
                    self.assertTrue(host_client._is_docker_request(request), request)
                    method, path = request['method'], request['path']
                    calls.append((method, path))
                    status, body = 200, {}
                    if path == f'/containers/{CID}/json':
                        status = 200 if state['container'] else 404
                        body = {'Id': CID, 'Name': '/box', 'State': {'Running': False, 'Status': 'exited'}}
                    elif path.startswith('/containers/json?'):
                        body = []
                    elif path.startswith('/containers/') and method == 'DELETE':
                        state['container'] = False; status = 204
                    elif path == '/volumes/create':
                        state['volume'] = True; status = 201; body = {'Name': 'data'}
                    elif path == '/volumes/data' and method == 'GET':
                        body = {'Name': 'data', 'Driver': 'local', 'Scope': 'local', 'CreatedAt': 'today'}
                    elif path.startswith('/volumes/data?'):
                        state['volume'] = False; status = 204
                    elif path == '/volumes':
                        body = {'Volumes': []}
                    elif path == '/networks' and method == 'GET':
                        body = [{'Id': NID, 'Name': 'net', 'Driver': 'bridge', 'Scope': 'local'}] if state['network'] else []
                    elif path == '/networks/create':
                        state['network'] = True; status = 201; body = {'Id': NID}
                    elif path in ('/networks/net', '/networks/' + NID) and method == 'GET':
                        body = {'Id': NID, 'Name': 'net', 'Driver': 'bridge', 'Scope': 'local', 'Internal': False,
                                'Containers': {CID: {}} if state['attached'] else {}}
                    elif path.endswith('/connect') or path.endswith('/disconnect'):
                        state['attached'] = path.endswith('/connect')
                    elif path == '/networks/' + NID and method == 'DELETE':
                        state['network'] = False; status = 204
                    else:
                        self.fail((method, path))
                    return {'status': status, 'body': json.dumps(body)}
                with patch.object(host_client, '_managed_profiles', return_value={'lab': {}}), \
                     patch.object(host_client, '_managed_argv', side_effect=lambda a, p, c: [c]), \
                     patch.object(host_client, '_exchange', side_effect=lambda a, data, **kw: engine(json.loads(data))), \
                     patch.object(host_client, '_resolve_outbound', return_value='agent'), \
                     patch.object(host_client, '_gateway_call', side_effect=lambda identity, req: engine(req)):
                    def run(operation, **params):
                        return json.loads(docker_local_action('lab', transport, 'docker_' + operation, params))
                    self.assertEqual(run('create_volume', name='data')['Name'], 'data')
                    self.assertTrue(run('remove_volume', name='data')['removed'])
                    self.assertTrue(run('create_network', name='net', internal=False)['created'])
                    self.assertTrue(run('change_network', network='net', container=CID, action='connect')['attached'])
                    with self.assertRaises(DockerError):
                        run('remove_network', network_id=NID)
                    self.assertFalse(run('change_network', network='net', container=CID, action='disconnect')['attached'])
                    self.assertTrue(run('remove_network', network_id=NID)['removed'])
                    self.assertTrue(run('remove_container', container_id=CID)['removed'])
                    self.assertIn(('GET', '/containers/' + CID + '/json'), calls)

    def test_preconditions_refuse_mutation(self):
        for transport in ('managed-ssh', 'outbound-agent'):
            with self.subTest(transport=transport):
                calls = []
                def request(target, method, path, data, *, transport):
                    calls.append((method, path))
                    if path == f'/containers/{CID}/json':
                        return {'status': 200, 'body': json.dumps({'Id': CID, 'Name': '/box',
                                'State': {'Running': True, 'Status': 'running'}})}
                    if path == '/volumes/data':
                        return {'status': 200, 'body': json.dumps({'Name': 'data', 'Driver': 'local', 'Scope': 'local'})}
                    if path.startswith('/containers/json?'):
                        return {'status': 200, 'body': json.dumps([{'Id': CID, 'Mounts': [{'Type': 'volume', 'Name': 'data'}]}])}
                    self.fail((method, path))
                with patch.object(host_client, 'docker_local_request', side_effect=request):
                    with self.assertRaises(DockerError):
                        docker_local_action('lab', transport, 'docker_remove_container', {'container_id': CID})
                    with self.assertRaises(DockerError):
                        docker_local_action('lab', transport, 'docker_remove_volume', {'name': 'data'})
                self.assertFalse(any(method == 'DELETE' for method, _ in calls))

    def test_protocol_rejects_unintended_mutations(self):
        for method, path in [('DELETE', f'/containers/{CID}?force=true&v=true'),
                             ('DELETE', '/networks/short'), ('POST', f'/networks/{NID}/delete'),
                             ('GET', '/containers/json?all=1'), ('DELETE', '/volumes/data?force=true')]:
            self.assertFalse(host_client._is_docker_request({'operation':'docker_local', 'method':method, 'path':path, 'data':None}))
