"""Synthetic MCP dispatch for Proxmox guest lifecycle policy."""
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, ResolvedOperation, Role, Scope
from homelab_commander.server import Server
from homelab_commander.tools import REGISTRY


class GuestLifecycleDispatchTest(unittest.TestCase):
    def test_delete_uses_existing_transport(self):
        from homelab_commander.proxmox_admin import _api
        with patch('homelab_commander.proxmox._configuration', return_value=('https://fixture', 'fixture-ref', None)), \
             patch('homelab_commander.proxmox._https_context', return_value=None), \
             patch('homelab_commander.credentials.resolve_token', return_value='synthetic-token'), \
             patch('homelab_commander.proxmox_admin.urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value = b'{"data":"UPID:fixture:1"}'
            self.assertEqual(_api('/nodes/node1/qemu/100', delete=True), 'UPID:fixture:1')
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.method, 'DELETE')
            self.assertEqual(request.full_url, 'https://fixture/api2/json/nodes/node1/qemu/100')

    def test_policy_and_provider_arguments(self):
        with TemporaryDirectory() as directory:
            store = PolicyStore(Path(directory) / 'policy.sqlite')
            actor = Actor('client:fixture', Role.EXTERNAL)
            operator = Actor('operator:fixture', Role.OPERATOR)
            registry = {name: REGISTRY[name] for name in ('proxmox_guest_migrate', 'proxmox_guest_delete')}
            guard = InvocationPolicy(DecisionAdapter(store), actor,
                lambda binding, params: ResolvedOperation(Scope.CONNECTED_SYSTEM, 'fixture'))
            server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                            local_writes=frozenset(registry), invocation_policy=guard)
            server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
            server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
            def invoke(name, params):
                binding = next(b for b in server.operation_bindings.values() if b.id == 'proxmox.' + name)
                return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{
                    'name':binding.tool,'arguments':{'operation':binding.id,'parameters':params}}})['result']
            guest = {'node':'node1','kind':'vm','vmid':100}
            revision = 0
            with patch('homelab_commander.proxmox_admin._api', return_value='UPID:node1:1:2:3:task:100:root@pam:') as api:
                for name, action, params, expected in (
                    ('proxmox_guest_migrate', 'guest.migrate', {**guest, 'destination_node':'node2'},
                     ('/nodes/node1/qemu/100/migrate', {'submit':True, 'form':{'target':'node2'}})),
                    ('proxmox_guest_delete', 'guest.delete', guest,
                     ('/nodes/node1/qemu/100', {'delete':True})),
                ):
                    api.reset_mock()
                    self.assertIn('approval required', invoke(name, params)['content'][0]['text'])
                    api.assert_not_called()
                    state = store.set_action(operator, revision, action, ask=False)
                    revision = state.revision
                    self.assertFalse(invoke(name, params)['isError'])
                    api.assert_called_once_with(expected[0], **expected[1])
                    state = store.set_action(operator, revision, action, forbidden=True)
                    revision = state.revision
                    self.assertIn('operation forbidden', invoke(name, params)['content'][0]['text'])
                    api.assert_called_once()
                api.reset_mock()
                self.assertTrue(invoke('proxmox_guest_migrate', {**guest, 'destination_node':'../bad'})['isError'])
                self.assertTrue(invoke('proxmox_guest_delete', {**guest, 'vmid':True})['isError'])
                api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
