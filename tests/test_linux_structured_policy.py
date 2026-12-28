"""Synthetic end-to-end policy and transport coverage for Linux actions."""
import json
import os
import shlex
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from homelab_commander.semantic_approvals import SemanticApprovalQueue
from homelab_commander.server import Server, configured_registry
from test_structured_host_policy import report


class LinuxStructuredTest(TestCase):
    def test_registered_dispatch_policy_and_independent_transports(self):
        cases = [(f'service_{v}', f'service.{v}', {'unit': 'demo.service'}, ['systemctl', v, '--', 'demo.service'])
                 for v in ('start', 'stop', 'restart', 'enable', 'disable')]
        cases += [('system_reboot', 'system.reboot', {}, ['systemctl', 'reboot']),
                  ('system_shutdown', 'system.shutdown', {}, ['systemctl', 'poweroff']),
                  ('process_manage', 'process.manage', {'pid': 42, 'signal': 'TERM'}, ['kill', '-s', 'TERM', '--', '42']),
                  ('file_create_directory', 'file.create', {'path': '/tmp/new dir'}, ['mkdir', '--', '/tmp/new dir']),
                  ('file_move', 'file.move', {'source': '/tmp/a', 'destination': '/tmp/b'}, ['mv', '--', '/tmp/a', '/tmp/b']),
                  ('file_delete', 'file.delete', {'path': '/tmp/a'}, ['rm', '--', '/tmp/a']),
                  ('file_permissions', 'file.permissions', {'path': '/tmp/a', 'mode': 'u+x'}, ['chmod', '--', 'u+x', '/tmp/a'])]
        cases += [
            ('package_install', 'package.install', {'manager': 'apt-get', 'package': 'demo'}, ['apt-get', 'install', '--', 'demo']),
            ('package_remove', 'package.remove', {'manager': 'apk', 'package': 'demo'}, ['apk', 'del', '--', 'demo']),
            ('package_sources', 'package.sources', {'action': 'remove', 'source': 'ppa:example/demo'}, ['add-apt-repository', '--remove', '--', 'ppa:example/demo']),
            ('account_manage', 'account.manage', {'action': 'add', 'account': 'demo'}, ['useradd', '--', 'demo']),
            ('group_manage', 'group.manage', {'action': 'delete', 'group': 'demo'}, ['groupdel', '--', 'demo']),
            ('rights_manage', 'rights.manage', {'path': '/tmp/demo', 'acl': 'u:demo:r'}, ['setfacl', '-m', 'u:demo:r', '--', '/tmp/demo']),
            ('network_interface', 'network.interface', {'interface': 'eth0', 'state': 'up'}, ['ip', 'link', 'set', 'dev', 'eth0', 'up']),
            ('network_address', 'network.address', {'action': 'add', 'address': '192.0.2.1/24', 'interface': 'eth0'}, ['ip', 'address', 'add', '192.0.2.1/24', 'dev', 'eth0']),
            ('network_routing', 'network.routing', {'action': 'del', 'destination': 'default', 'gateway': '192.0.2.1'}, ['ip', 'route', 'del', 'default', 'via', '192.0.2.1']),
            ('network_dns', 'network.dns', {'interface': 'eth0', 'server': '192.0.2.53'}, ['resolvectl', 'dns', 'eth0', '192.0.2.53']),
            ('network_firewall', 'network.firewall', {'action': 'allow', 'rule': '443'}, ['ufw', 'allow', '443']),
            ('storage_mount', 'storage.mount', {'device': '/dev/fixture', 'mountpoint': '/mnt/demo'}, ['mount', '--', '/dev/fixture', '/mnt/demo']),
            ('storage_format', 'storage.format', {'filesystem': 'ext4', 'device': '/dev/fixture'}, ['mkfs', '-t', 'ext4', '--', '/dev/fixture']),
            ('backup_delete', 'backup.delete', {'path': '/tmp/backup'}, ['rm', '--', '/tmp/backup']),
            ('shell_script', 'shell.script', {'script': 'printf fixture'}, ['/bin/sh', '-c', 'printf fixture']),
        ]
        for transport in ('agent', 'ssh'):
            with self.subTest(transport=transport), TemporaryDirectory() as tmp:
                links = Path(tmp) / 'links.json'
                links.write_text(json.dumps({'lab': 'fixture-agent'}))
                env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)} if transport == 'agent' else {'HOMELAB_COMMANDER_SSH_STATE': tmp}
                profiles = {} if transport == 'agent' else {'lab': {}}
                with patch.dict(os.environ, env, clear=True), \
                     patch('homelab_commander.host_client._managed_profiles', return_value=profiles), \
                     patch('homelab_commander.host_client._managed_argv', side_effect=lambda alias, profile, cmd: [cmd]) as ssh_args, \
                     patch('homelab_commander.host_client._gateway_call', return_value=report()) as gateway, \
                     patch('homelab_commander.host_client._exchange', return_value=b'\n__COMMANDER_GUEST_EXIT__=0\n') as exchange:
                    registry = configured_registry(os.environ)
                    store = PolicyStore(Path(tmp) / 'policy.sqlite')
                    operator = Actor('operator:fixture', Role.OPERATOR)
                    queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                    guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                    server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                    local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                    server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                    server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                    def call(tool, args):
                        return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':tool,'arguments':args}})['result']
                    ids = {x['id'] for x in json.loads(call('operation_discover', {})['content'][0]['text'])['operations']}
                    revision = 0
                    for name, action, params, expected in cases:
                        operation = 'core.commander_linux_' + name
                        self.assertIn(operation, ids)
                        binding = next(b for b in server.operation_bindings.values() if b.id == operation)
                        request = {'operation': operation, 'parameters': {'target':'lab', **params}}
                        gateway.reset_mock(); exchange.reset_mock(); ssh_args.reset_mock()
                        pending = json.loads(call(binding.tool, request)['content'][0]['text'])
                        self.assertEqual(pending['status'], 'approval required')
                        gateway.assert_not_called(); exchange.assert_not_called()
                        self.assertTrue(queue.decide(operator, pending['job_id'], approve=False))
                        server.resume_semantic_approval(pending['job_id'])
                        gateway.assert_not_called(); exchange.assert_not_called()
                        pending = json.loads(call(binding.tool, request)['content'][0]['text'])
                        self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                        self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                        if transport == 'agent':
                            self.assertEqual(gateway.call_args.args[1]['argv'], expected)
                            exchange.assert_not_called()
                        else:
                            self.assertEqual(shlex.split(ssh_args.call_args.args[2])[-len(expected):], expected)
                            gateway.assert_not_called()
                        gateway.reset_mock(); exchange.reset_mock()
                        revision = store.set_action(operator, revision, action, ask=False).revision
                        self.assertFalse(call(binding.tool, request)['isError'])
                        self.assertTrue(gateway.called if transport == 'agent' else exchange.called)
                        gateway.reset_mock(); exchange.reset_mock()
                        revision = store.set_action(operator, revision, action, forbidden=True).revision
                        self.assertIn('operation forbidden', call(binding.tool, request)['content'][0]['text'])
                        gateway.assert_not_called(); exchange.assert_not_called()

    def test_additional_platform_argv_variants(self):
        from homelab_commander.structured_host import linux_tools
        from homelab_commander.tools import Tool
        tools = {t.name: t for t in linux_tools(Tool, {'lab': {}})}
        cases = [
            ('package_install', {'manager': 'dnf', 'package': 'demo'}, ['dnf', 'install', '--', 'demo']),
            ('package_install', {'manager': 'apk', 'package': 'demo'}, ['apk', 'add', '--', 'demo']),
            ('package_remove', {'manager': 'apt-get', 'package': 'demo'}, ['apt-get', 'remove', '--', 'demo']),
            ('package_sources', {'action': 'add', 'source': 'ppa:example/demo'}, ['add-apt-repository', '--', 'ppa:example/demo']),
            ('account_manage', {'action': 'delete', 'account': 'demo'}, ['userdel', '--', 'demo']),
            ('group_manage', {'action': 'add', 'group': 'demo'}, ['groupadd', '--', 'demo']),
            ('network_firewall', {'action': 'deny', 'rule': '443'}, ['ufw', 'deny', '443']),
        ]
        with patch('homelab_commander.host_client.host_exec', return_value=report()) as host:
            for name, params, expected in cases:
                tools['commander_linux_' + name].handler({'target': 'lab', **params})
                self.assertEqual(host.call_args.args, ('lab', expected))

    def test_invalid_arguments_never_reach_transport(self):
        from homelab_commander.structured_host import linux_tools
        from homelab_commander.tools import Tool
        tools = {t.name: t for t in linux_tools(Tool, {'lab': {}})}
        cases = [('process_manage', {'pid': 0, 'signal': 'TERM'}),
                 ('process_manage', {'pid': True, 'signal': 'TERM'}),
                 ('process_manage', {'pid': 42, 'signal': 'TERM;id'}),
                 ('file_delete', {'path': 'bad\x00path'}),
                 ('service_start', {'unit': ''}),
                 ('system_reboot', {'extra': 'x'})]
        with patch('homelab_commander.host_client.host_exec') as host:
            for name, params in cases:
                tool = tools['commander_linux_' + name]
                self.assertFalse(tool.validate_arguments({'target': 'lab', **params}))
                with self.assertRaises(Exception):
                    tool.handler({'target': 'lab', **params})
            host.assert_not_called()
