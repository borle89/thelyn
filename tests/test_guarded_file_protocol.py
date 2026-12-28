import unittest
from unittest.mock import patch

from homelab_commander import host_client


class GuardedFileProtocolTests(unittest.TestCase):
    def test_gateway_discovery_and_guarded_dispatch(self):
        calls = []
        def gateway(identity, request):
            calls.append(request)
            if request['operation'] == 'file_effect':
                return {'status': 'ok', 'effect': 'create'}
            return {'status': 'ok', 'bytes': 1}
        with patch.object(host_client, '_resolve_outbound', return_value='agent'), patch.object(host_client, '_gateway_call', side_effect=gateway):
            effect = host_client.discover_file_effect('host', '/tmp/a')
            token = host_client._file_write_effect.set(effect)
            try:
                host_client.file_write('host', '/tmp/a', 'YQ==')
            finally:
                host_client._file_write_effect.reset(token)
        self.assertEqual([x['operation'] for x in calls], ['file_effect', 'file_create_guarded'])
        self.assertEqual(calls[0]['path'], calls[1]['path'])
        for call in calls:
            self.assertTrue(host_client._is_file_transfer(call))

    def test_raced_target_returns_error(self):
        with patch.object(host_client, '_resolve_outbound', return_value='agent'), patch.object(host_client, '_gateway_call', return_value={'status': 'error', 'code': 'target_changed'}):
            token = host_client._file_write_effect.set('change')
            try:
                result = host_client.file_write('host', '/tmp/a', 'YQ==')
            finally:
                host_client._file_write_effect.reset(token)
        self.assertEqual(result['code'], 'target_changed')

    def test_old_agent_does_not_fall_back(self):
        with patch.object(host_client, '_resolve_outbound', return_value='agent'), patch.object(host_client, '_gateway_call', side_effect=host_client.HostClientError('Installed agent does not support guarded file operations')):
            with self.assertRaises(host_client.HostClientError):
                host_client.discover_file_effect('host', '/tmp/a')

class ManagedSshFileProgramTests(unittest.TestCase):
    def test_create_change_and_guards_on_real_files(self):
        import json
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'item'
            def run(operation, content=None):
                request = {'operation': operation, 'path': str(path)}
                if content is not None:
                    request['content_base64'] = content
                result = subprocess.run([sys.executable, '-c', host_client._SSH_FILE],
                                        input=json.dumps(request), text=True, capture_output=True, check=True)
                return json.loads(result.stdout)
            self.assertEqual(run('file_effect')['effect'], 'create')
            self.assertEqual(run('file_create_guarded', 'YQ==')['status'], 'ok')
            inode = os.stat(path).st_ino
            self.assertEqual(run('file_create_guarded', 'Yg==')['code'], 'target_changed')
            self.assertEqual(run('file_effect')['effect'], 'change')
            self.assertEqual(run('file_change_guarded', 'YmM=')['status'], 'ok')
            self.assertEqual(path.read_bytes(), b'bc')
            self.assertEqual(os.stat(path).st_ino, inode)
            path.unlink()
            self.assertEqual(run('file_change_guarded', 'YQ==')['code'], 'target_changed')
            self.assertFalse(path.exists())

class FileControllerTests(unittest.TestCase):
    def test_controller_discovers_effect_before_allow_and_deny(self):
        import json
        import subprocess
        import sys
        import tempfile
        from io import StringIO
        from pathlib import Path
        from homelab_commander.api_tools import api_tools
        from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, ResolvedOperation, Role, Scope
        from homelab_commander.server import Server
        from homelab_commander.tools import Tool
        with tempfile.TemporaryDirectory() as directory:
            store = PolicyStore(Path(directory) / 'policy.db')
            operator = Actor('operator', Role.OPERATOR)
            client = Actor('client', Role.EXTERNAL)
            with patch.object(host_client, '_managed_profiles', return_value={'box': {}}), \
                 patch.object(host_client, '_resolve_outbound', return_value=None), \
                 patch.object(host_client, '_managed_argv', return_value=['ssh']), \
                 patch.object(host_client, '_exchange', side_effect=lambda argv, data, **kw: json.loads(subprocess.run(
                     [sys.executable, '-c', host_client._SSH_FILE], input=data, capture_output=True, check=True).stdout)):
                provider = host_client.host_agent_api_operations({})
                registry = {t.name: t for t in api_tools(Tool, {'host-agent': provider})}
                policy = InvocationPolicy(DecisionAdapter(store), client,
                    lambda binding, params: ResolvedOperation(Scope.CONNECTED_SYSTEM, 'host:box'))
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=policy)
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'test','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                binding = next(b for b in server.operation_bindings.values() if b.id == 'host-agent.file_write')
                path = Path(directory) / 'file'
                def invoke():
                    return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':binding.tool,'arguments':{'operation':binding.id,'parameters':{'target':'box','path':str(path),'content_base64':'YQ=='}}}})['result']
                self.assertTrue(invoke()['isError'])
                self.assertFalse(path.exists())
                state = store.set_action(operator, 0, 'file.create', ask=False)
                self.assertFalse(invoke()['isError'])
                self.assertEqual(path.read_bytes(), b'a')
                store.set_action(operator, state.revision, 'file.change', forbidden=True)
                self.assertTrue(invoke()['isError'])
                self.assertEqual(path.read_bytes(), b'a')
