"""Focused Docker create and rename host transport fixtures."""
import json
import os
import unittest
from unittest.mock import patch

from homelab_commander import host_client
from homelab_commander.docker import DockerError
from homelab_commander.structured_host import docker_local_action

CID = 'a' * 64
IMAGE = 'sha256:' + 'b' * 64


class DockerLocalHostTests(unittest.TestCase):
    def test_create_and_rename_on_both_routes(self):
        for transport in ('managed-ssh', 'outbound-agent'):
            with self.subTest(transport=transport):
                requests = []
                name = ['sample']
                payload = {}
                def engine(request):
                    requests.append(request)
                    path = request['path']
                    if path == '/networks/net':
                        return {'status': 200, 'body': json.dumps({'Id': 'c'*64, 'Name': 'net', 'Driver': 'bridge', 'Containers': {}})}
                    if path == '/volumes/data':
                        return {'status': 200, 'body': json.dumps({'Name': 'data', 'Driver': 'local', 'Scope': 'local', 'CreatedAt': 'now'})}
                    if path.startswith('/containers/create?'):
                        payload.update(request['data'])
                        return {'status': 201, 'body': json.dumps({'Id': CID})}
                    if '/rename?' in path:
                        name[0] = 'renamed'
                        return {'status': 204, 'body': ''}
                    if path == '/containers/' + CID + '/json':
                        return {'status': 200, 'body': json.dumps({'Id': CID, 'Name': '/' + name[0], 'Image': IMAGE,
                            'State': {'Running': False, 'Status': 'created'},
                            'Config': {'Env': payload.get('Env', []), 'Healthcheck': payload.get('Healthcheck')},
                            'HostConfig': {'NetworkMode': 'net'},
                            'Mounts': [{'Type': 'volume', 'Name': 'data', 'Destination': '/data', 'RW': True}]})}
                    self.fail(path)
                def exchange(argv, data, **kwargs):
                    self.assertNotIn('secret-value', repr(argv))
                    return engine(json.loads(data))
                with patch.object(host_client, '_managed_profiles', return_value={'lab': {}}), \
                     patch.object(host_client, '_managed_argv', side_effect=lambda a, p, c: [c]), \
                     patch.object(host_client, '_exchange', side_effect=exchange), \
                     patch.object(host_client, '_resolve_outbound', return_value='agent'), \
                     patch.object(host_client, '_gateway_call', side_effect=lambda identity, req: engine(req)):
                    result = json.loads(docker_local_action('lab', transport, 'docker_create_container', {
                        'name': 'sample', 'image_id': IMAGE, 'network': 'net', 'volume': 'data',
                        'destination': '/data', 'environment': {'TOKEN': 'secret-value'},
                        'healthcheck': {'command': ['echo', 'two words'], 'retries': 2}}))
                    self.assertEqual(result['id'], CID)
                    self.assertEqual(payload['Env'], ['TOKEN=secret-value'])
                    self.assertEqual(payload['Healthcheck']['Test'], ['CMD', 'echo', 'two words'])
                    result = json.loads(docker_local_action('lab', transport, 'docker_rename_container', {
                        'container_id': CID, 'expected_name': 'sample', 'new_name': 'renamed'}))
                    self.assertTrue(result['changed'])
                    self.assertEqual(requests[-1]['path'], '/containers/' + CID + '/json')

    def test_host_only_create_registration_and_approval(self):
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from homelab_commander.policy_resolver import configured_resolver
        from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
        from homelab_commander.semantic_approvals import SemanticApprovalQueue
        from homelab_commander.server import Server, configured_registry
        for transport in ('agent', 'ssh'):
            with self.subTest(transport=transport), TemporaryDirectory() as tmp:
                links = Path(tmp) / 'links.json'
                links.write_text(json.dumps({'lab': 'fixture-agent'}))
                env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)} if transport == 'agent' else {'HOMELAB_COMMANDER_SSH_STATE': tmp}
                with patch.dict(os.environ, env, clear=True), \
                     patch.object(host_client, '_managed_profiles', return_value={'lab': {}} if transport == 'ssh' else {}), \
                     patch('homelab_commander.structured_host.docker_local_action', return_value='{"created":true}') as action:
                    registry = configured_registry(os.environ)
                    store = PolicyStore(Path(tmp) / 'policy.sqlite')
                    operator = Actor('operator:fixture', Role.OPERATOR)
                    guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                    queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                    server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry), local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                    server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                    server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                    binding = next(b for b in server.operation_bindings.values() if b.id == 'docker.docker_create_container')
                    params = {'target':'lab', 'name':'sample', 'image_id':IMAGE, 'environment':{'TOKEN':'secret-value'}}
                    response = server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':binding.tool,'arguments':{'operation':binding.id,'parameters':params}}})['result']
                    pending = json.loads(response['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    action.assert_not_called()
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                    action.assert_called_once()

    def test_ssh_program_uses_unix_socket_and_stdin(self):
        import http.server
        import socketserver
        import subprocess
        import tempfile
        import threading
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'docker.sock')
            captured = []
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_POST(self):
                    captured.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                    self.send_response(201)
                    self.end_headers()
                    self.wfile.write(b'{"Id":"fixture"}')
                def log_message(self, *args):
                    pass
            class Server(socketserver.UnixStreamServer):
                pass
            try:
                server = Server(path, Handler)
            except PermissionError:
                self.skipTest('Sandbox does not permit Unix socket bind')
            with server:
                thread = threading.Thread(target=server.handle_request)
                thread.start()
                script = host_client._SSH_DOCKER.replace('/var/run/docker.sock', path)
                request = {'method': 'POST', 'path': '/containers/create?name=sample',
                           'data': {'Env': ['TOKEN=secret-value'], 'Healthcheck': {'Test': ['CMD', 'echo', 'two words']}}}
                result = subprocess.run(['python3', '-c', script], input=json.dumps(request),
                                        capture_output=True, text=True, timeout=5, check=True)
                thread.join(timeout=5)
            self.assertEqual(json.loads(result.stdout)['status'], 201)
            self.assertEqual(captured[0][1], request['data'])

    def test_rejects_unrelated_routes_and_unconfirmed_response(self):
        for path in ('/containers/json', '/images/create', '/containers/a/start', 'http://example.test/'):
            self.assertFalse(host_client._is_docker_request({'operation': 'docker_local', 'method': 'POST', 'path': path, 'data': {}}))
        with patch.object(host_client, '_resolve_outbound', return_value='agent'), \
             patch.object(host_client, '_gateway_call', return_value={'error': 'failure'}):
            with self.assertRaises(DockerError):
                docker_local_action('lab', 'outbound-agent', 'docker_create_container', {'name': 'sample', 'image_id': IMAGE})


if __name__ == '__main__':
    unittest.main()

class DockerHostLifecycleTests(unittest.TestCase):
    def test_start_uses_identity_and_state_readback_on_both_transports(self):
        for transport in ('managed-ssh', 'outbound-agent'):
            with self.subTest(transport=transport):
                running = [False]
                calls = []
                def request(target, method, path, data, *, transport):
                    calls.append((method, path))
                    if method == 'POST':
                        running[0] = True
                        return {'status': 204, 'body': ''}
                    return {'status': 200, 'body': json.dumps({'Id': CID, 'Name': '/sample',
                        'State': {'Running': running[0], 'Status': 'running' if running[0] else 'exited'}})}
                with patch.object(host_client, 'docker_local_request', side_effect=request):
                    result = json.loads(docker_local_action('lab', transport, 'docker_start_container', {'container': CID}))
                self.assertTrue(result['running'])
                self.assertEqual(calls, [('GET', f'/containers/{CID}/json'),
                                         ('POST', f'/containers/{CID}/start'),
                                         ('GET', f'/containers/{CID}/json')])

    def test_protocol_rejects_lifecycle_get_and_unlisted_action(self):
        base = {'operation': 'docker_local', 'data': None}
        self.assertFalse(host_client._is_docker_request({**base, 'method': 'GET', 'path': f'/containers/{CID}/start'}))
        self.assertFalse(host_client._is_docker_request({**base, 'method': 'POST', 'path': f'/containers/{CID}/kill'}))
