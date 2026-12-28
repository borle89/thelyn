"""Synthetic MCP calls through the real structured host and agent transport."""
import base64
import json
import os
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from homelab_commander.policy_resolver import configured_resolver
from homelab_commander.policy_runtime import Actor, DecisionAdapter, InvocationPolicy, PolicyStore, Role
from homelab_commander.server import Server, configured_registry
from homelab_commander.semantic_approvals import SemanticApprovalQueue


def report(output=''):
    return {'status': 'exited', 'exit_code': 0, 'signal': None, 'failure': None,
            'stdout_base64': base64.b64encode(output.encode()).decode(), 'stderr_base64': '',
            'stdout_truncated': False, 'stderr_truncated': False}


class StructuredHostPolicyTest(TestCase):
    def test_host_only_discovery_policy_and_argv(self):
        with TemporaryDirectory() as tmp:
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'lab': 'fixture-agent'}))
            env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links)}
            with patch.dict(os.environ, env, clear=True):
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                    'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                def call(tool, args):
                    return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call',
                                          'params':{'name':tool,'arguments':args}})['result']
                discovered = json.loads(call('operation_discover', {})['content'][0]['text'])['operations']
                ids = {x['id'] for x in discovered}
                self.assertIn('proxmox.proxmox_guest_power', ids)
                self.assertIn('docker.docker_start_container', ids)
                revision = 0
                cases = [('proxmox.proxmox_guest_power', 'guest.start',
                          {'target':'lab','node':'node1','kind':'vm','vmid':100,'action':'start'},
                          [['hostname','-s'], ['test','-f','/etc/pve/nodes/node1/qemu-server/100.conf'], ['pvesh','create','/nodes/node1/qemu/100/status/start','--output-format','json']]),
                         ('proxmox.proxmox_guest_resources', 'guest.change',
                          {'target':'lab','node':'node1','kind':'vm','vmid':100,'digest':'a'*40,'cores':2},
                          [['hostname','-s'], ['test','-f','/etc/pve/nodes/node1/qemu-server/100.conf'],
                           ['pvesh','set','/nodes/node1/qemu/100/config','--digest','a'*40,'--cores','2'],
                           ['pvesh','get','/nodes/node1/qemu/100/config','--output-format','json']]),
                         ('proxmox.proxmox_guest_power', 'guest.stop',
                          {'target':'lab','node':'node1','kind':'container','vmid':101,'action':'shutdown'},
                          [['hostname','-s'], ['test','-f','/etc/pve/nodes/node1/lxc/101.conf'], ['pvesh','create','/nodes/node1/lxc/101/status/shutdown','--output-format','json']]),
                         ('docker.docker_start_container', 'container.start',
                          {'target':'lab','container':'web'}, []),
                         ('docker.docker_stop_container', 'container.stop',
                          {'target':'lab','container':'web'}, [])]
                for operation, action, params, expected in cases:
                    binding = next(b for b in server.operation_bindings.values() if b.id == operation)
                    request = {'operation':operation, 'parameters':params}
                    with patch('homelab_commander.host_client._gateway_call') as gateway, \
                         patch('homelab_commander.structured_host.docker_local_action', return_value='{}') as docker_action:
                        gateway.side_effect = lambda identity, request: report(
                            'node1\n' if request['argv'] == ['hostname','-s'] else
                            json.dumps({'cores': 2, 'digest': 'b'*40}) if request['argv'][:2] == ['pvesh', 'get'] else
                            json.dumps('UPID:node1:1:2:3:task:100:root@pam:') if request['argv'][:2] == ['pvesh', 'create'] else '')
                        pending = json.loads(call(binding.tool, request)['content'][0]['text'])
                        self.assertEqual(pending['status'], 'approval required')
                        gateway.assert_not_called()
                        self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                        self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                        self.assertEqual([x.args[1]['argv'] for x in gateway.call_args_list], expected)
                        if operation.startswith('docker.'):
                            docker_action.assert_called_once_with('lab', 'outbound-agent', operation.split('.')[1], {'container': 'web'})
                            docker_action.reset_mock()
                        gateway.reset_mock()
                        revision = store.set_action(operator, revision, action, ask=False).revision
                        self.assertFalse(call(binding.tool, request)['isError'])
                        self.assertEqual([x.args[1]['argv'] for x in gateway.call_args_list], expected)
                        self.assertTrue(all(x.args[0] == 'fixture-agent' for x in gateway.call_args_list))
                        gateway.reset_mock()
                        revision = store.set_action(operator, revision, action, forbidden=True).revision
                        self.assertIn('operation forbidden', call(binding.tool, request)['content'][0]['text'])
                        gateway.assert_not_called()

    def test_managed_ssh_only_discovery_and_policy(self):
        import shlex
        with TemporaryDirectory() as tmp:
            env = {'HOMELAB_COMMANDER_SSH_STATE': tmp}
            with patch.dict(os.environ, env, clear=True), \
                 patch('homelab_commander.host_client._managed_profiles', return_value={'lab': {}}), \
                 patch('homelab_commander.host_client._managed_argv', side_effect=lambda alias, profile, cmd: [cmd]) as ssh_argv, \
                 patch('homelab_commander.host_client._gateway_call') as gateway, \
                 patch('homelab_commander.host_client._exchange') as exchange, \
                 patch('homelab_commander.structured_host.docker_local_action', return_value='{}') as docker_action:
                def reply(argv, data, **kwargs):
                    parts = shlex.split(argv[0])
                    output = ('node1\n' if parts[-2:] == ['hostname', '-s'] else
                              json.dumps('UPID:node1:1:2:3:task:100:root@pam:') if 'pvesh' in parts and 'create' in parts else '')
                    return (output + '\n__COMMANDER_GUEST_EXIT__=0\n').encode()
                exchange.side_effect = reply
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                    'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                def call(tool, args):
                    return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call',
                                          'params':{'name':tool,'arguments':args}})['result']
                ids = {x['id'] for x in json.loads(call('operation_discover', {})['content'][0]['text'])['operations']}
                cases = [('proxmox.proxmox_guest_power', 'guest.start',
                          {'target':'lab','node':'node1','kind':'vm','vmid':100,'action':'start'}, ['pvesh','create','/nodes/node1/qemu/100/status/start','--output-format','json']),
                         ('proxmox.proxmox_guest_power', 'guest.stop',
                          {'target':'lab','node':'node1','kind':'container','vmid':101,'action':'shutdown'}, ['pvesh','create','/nodes/node1/lxc/101/status/shutdown','--output-format','json']),
                         ('docker.docker_start_container', 'container.start', {'target':'lab','container':'web'}, ['docker','start','web']),
                         ('docker.docker_stop_container', 'container.stop', {'target':'lab','container':'web'}, ['docker','stop','web'])]
                revision = 0
                for operation, action, params, expected in cases:
                    self.assertIn(operation, ids)
                    binding = next(b for b in server.operation_bindings.values() if b.id == operation)
                    request = {'operation':operation, 'parameters':params}
                    exchange.reset_mock()
                    pending = json.loads(call(binding.tool, request)['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    exchange.assert_not_called()
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                    if operation.startswith('docker.'):
                        docker_action.assert_called_once_with('lab', 'managed-ssh', operation.split('.')[1], {'container':'web'})
                        docker_action.reset_mock()
                    else:
                        self.assertEqual(shlex.split(ssh_argv.call_args.args[2])[-len(expected):], expected)
                    exchange.reset_mock()
                    revision = store.set_action(operator, revision, action, ask=False).revision
                    self.assertFalse(call(binding.tool, request)['isError'])
                    self.assertTrue(exchange.called if operation.startswith('proxmox.') else docker_action.called)
                    docker_action.reset_mock()
                    exchange.reset_mock()
                    revision = store.set_action(operator, revision, action, forbidden=True).revision
                    self.assertIn('operation forbidden', call(binding.tool, request)['content'][0]['text'])
                    exchange.assert_not_called()
                gateway.assert_not_called()

    def test_api_only_discovery_and_policy(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / 'proxmox.json'
            config.write_text('{"url":"https://fixture.invalid:8006","credential_ref":"fixture"}')
            config.chmod(0o600)
            env = {'HOMELAB_COMMANDER_PROXMOX_CONFIG': str(config),
                   'HOMELAB_COMMANDER_DOCKER_SOCKET': '/tmp/synthetic.sock'}
            with patch.dict(os.environ, env, clear=True), \
                 patch('homelab_commander.proxmox_admin._api', return_value='UPID:node1:1:2:3:task:100:root@pam:') as api, \
                 patch('homelab_commander.docker.Docker.start', return_value={'running':True}) as start, \
                 patch('homelab_commander.docker.Docker.stop', return_value={'running':False}) as stop, \
                 patch('homelab_commander.host_client.host_exec') as host:
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                    'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                def call(tool, args):
                    return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call',
                                          'params':{'name':tool,'arguments':args}})['result']
                ids = {x['id'] for x in json.loads(call('operation_discover', {})['content'][0]['text'])['operations']}
                cases = [('proxmox.proxmox_guest_power', 'guest.start',
                          {'node':'node1','kind':'vm','vmid':100,'action':'start'}, api),
                         ('proxmox.proxmox_guest_power', 'guest.stop',
                          {'node':'node1','kind':'container','vmid':101,'action':'shutdown'}, api),
                         ('docker.docker_start_container', 'container.start', {'container':'web'}, start),
                         ('docker.docker_stop_container', 'container.stop', {'container':'web'}, stop)]
                revision = 0
                for operation, action, params, provider in cases:
                    self.assertIn(operation, ids)
                    binding = next(b for b in server.operation_bindings.values() if b.id == operation)
                    request = {'operation':operation, 'parameters':params}
                    provider.reset_mock()
                    pending = json.loads(call(binding.tool, request)['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    provider.assert_not_called()
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                    provider.assert_called_once()
                    provider.reset_mock()
                    revision = store.set_action(operator, revision, action, ask=False).revision
                    self.assertFalse(call(binding.tool, request)['isError'])
                    provider.assert_called_once()
                    provider.reset_mock()
                    revision = store.set_action(operator, revision, action, forbidden=True).revision
                    self.assertIn('operation forbidden', call(binding.tool, request)['content'][0]['text'])
                    provider.assert_not_called()
                host.assert_not_called()

    def test_api_and_host_use_same_policy_action(self):
        from homelab_commander.action_policy import classify
        from homelab_commander.api_tools import bindings
        from homelab_commander.structured_host import host_tool, proxmox_argv, docker_argv
        from homelab_commander.tools import REGISTRY, Tool
        from homelab_commander.docker_tools import docker_tools
        tools = [REGISTRY['proxmox_guest_power'], next(t for t in docker_tools(Tool) if t.name == 'docker_start_container')]
        for original in tools:
            factory = proxmox_argv if original.name.startswith('proxmox') else docker_argv('start')
            host = host_tool(original, {'lab': {}}, factory, proxmox=original.name.startswith('proxmox'))
            api_binding = next(iter(bindings({original.name: original}).values()))
            host_binding = next(iter(bindings({host.name: host}).values()))
            self.assertEqual(api_binding.id, host_binding.id)
            params = {'action': 'start'} if original.name.startswith('proxmox') else {'container': 'web'}
            self.assertEqual(classify(api_binding, params), classify(host_binding, {**params, 'target': 'lab'}))

    def test_mismatch_refuses_action(self):
        from homelab_commander.structured_host import host_tool, proxmox_argv
        from homelab_commander.tools import REGISTRY
        tool = host_tool(REGISTRY['proxmox_guest_power'], {'lab': {}}, proxmox_argv, proxmox=True)
        with patch('homelab_commander.host_client.host_exec', return_value={'exit_code':0,'stdout':'other\n'}) as run:
            with self.assertRaises(Exception):
                tool.handler({'target':'lab','node':'node1','kind':'vm','vmid':100,'action':'start'})
            self.assertEqual(run.call_count, 1)

class SimultaneousStructuredRoutesTest(TestCase):
    def test_dispatch_selects_each_provider_under_same_policy(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / 'proxmox.json'
            config.write_text('{"url":"https://fixture.invalid:8006","credential_ref":"fixture"}')
            config.chmod(0o600)
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'agentbox': 'agent-1'}))
            env = {'HOMELAB_COMMANDER_PROXMOX_CONFIG': str(config),
                   'HOMELAB_COMMANDER_DOCKER_SOCKET': '/tmp/synthetic.sock',
                   'HOMELAB_COMMANDER_AGENT_LINKS': str(links), 'HOMELAB_COMMANDER_SSH_STATE': tmp}
            with patch.dict(os.environ, env, clear=True), \
                 patch('homelab_commander.host_client._managed_profiles', return_value={'sshbox': {}}), \
                 patch('homelab_commander.docker.Docker.start', return_value={'running': True}) as api, \
                 patch('homelab_commander.structured_host.docker_local_action', return_value='{}') as host:
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                resolver = configured_resolver()
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), resolver)
                queue = SemanticApprovalQueue(Path(tmp) / 'queue.sqlite')
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard, semantic_approval_queue=queue)
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                    'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                discovery = server.handle({'jsonrpc':'2.0','id':3,'method':'tools/call',
                    'params':{'name':'operation_discover','arguments':{}}})['result']
                operations = {op['id']: op for op in json.loads(discovery['content'][0]['text'])['operations']}
                for name in ('docker_create_container', 'docker_start_container', 'docker_stop_container'):
                    self.assertIn('api:configured', operations['docker.' + name]['targets'])
                    self.assertIn('host:sshbox', operations['docker.' + name]['targets'])
                self.assertIn('api:configured', operations['proxmox.proxmox_guest_power']['targets'])
                binding = next(b for b in server.operation_bindings.values() if b.id == 'docker.docker_start_container')
                revision = 0
                for target, identity in [(None, 'docker:configured'), ('api:configured', 'docker:configured'), ('host:sshbox', 'host:sshbox'),
                                         ('host:agentbox', 'agent:agent-1')]:
                    params = {'container':'web', **({'target':target} if target else {})}
                    self.assertEqual(resolver(binding, params).target, identity)
                    request = {'jsonrpc':'2.0','id':2,'method':'tools/call', 'params':{
                        'name':binding.tool,'arguments':{'operation':binding.id,'parameters':params}}}
                    def call():
                        return server.handle(request)['result']
                    revision = store.set_action(operator, revision, 'container.start', forbidden=False, ask=True).revision
                    api.reset_mock(); host.reset_mock()
                    pending = json.loads(call()['content'][0]['text'])
                    self.assertEqual(pending['status'], 'approval required')
                    api.assert_not_called(); host.assert_not_called()
                    self.assertTrue(queue.decide(operator, pending['job_id'], approve=True))
                    self.assertFalse(server.resume_semantic_approval(pending['job_id'])['isError'])
                    if target and target != 'api:configured':
                        host.assert_called_once_with(target[5:], 'managed-ssh' if target == 'host:sshbox' else 'outbound-agent', 'docker_start_container', {'container':'web'})
                        api.assert_not_called()
                    else:
                        api.assert_called_once(); host.assert_not_called()
                    api.reset_mock(); host.reset_mock()
                    revision = store.set_action(operator, revision, 'container.start', ask=False).revision
                    self.assertFalse(call()['isError'])
                    self.assertEqual(api.call_count if target in (None, 'api:configured') else host.call_count, 1)
                    api.reset_mock(); host.reset_mock()
                    revision = store.set_action(operator, revision, 'container.start', forbidden=True).revision
                    self.assertIn('operation forbidden', call()['content'][0]['text'])
                    api.assert_not_called(); host.assert_not_called()

                for name, action, method, params in (
                    ('docker_create_container', 'container.create', 'create_container', {'name':'web', 'image_id':'a'*64}),
                    ('docker_stop_container', 'container.stop', 'stop', {'container':'web'}),
                ):
                    binding = next(b for b in server.operation_bindings.values() if b.id == 'docker.' + name)
                    revision = store.set_action(operator, revision, action, ask=False).revision
                    with patch('homelab_commander.docker.Docker.' + method, return_value={}) as local:
                        for target in ('api:configured', 'host:sshbox', 'host:agentbox'):
                            local.reset_mock(); host.reset_mock()
                            request = {'jsonrpc':'2.0','id':4,'method':'tools/call','params':{
                                'name':binding.tool,'arguments':{'operation':binding.id,
                                    'parameters':{**params, 'target':target}}}}
                            self.assertFalse(server.handle(request)['result']['isError'])
                            if target == 'api:configured':
                                if method == 'stop':
                                    local.assert_called_once_with('web')
                                else:
                                    local.assert_called_once_with(**params)
                                host.assert_not_called()
                            else:
                                local.assert_not_called()
                                host.assert_called_once_with(target[5:], 'managed-ssh' if target == 'host:sshbox' else 'outbound-agent', name, params)
                        local.reset_mock(); host.reset_mock()
                        request['params']['arguments']['parameters']['target'] = 'unknown'
                        self.assertTrue(server.handle(request)['result']['isError'])
                        local.assert_not_called(); host.assert_not_called()

                binding = next(b for b in server.operation_bindings.values() if b.id == 'proxmox.proxmox_guest_power')
                params = {'target':'api:configured','node':'node1','kind':'vm','vmid':100,'action':'start'}
                self.assertEqual(resolver(binding, params).target, 'proxmox:configured')
                store.set_action(operator, revision, 'guest.start', ask=False)
                with patch('homelab_commander.proxmox_admin._api', return_value='UPID:node1:1:2:3:task:100:root@pam:') as proxmox, \
                     patch('homelab_commander.host_client.host_exec') as host_exec:
                    result = server.handle({'jsonrpc':'2.0','id':5,'method':'tools/call','params':{
                        'name':binding.tool,'arguments':{'operation':binding.id,'parameters':params}}})['result']
                    self.assertFalse(result['isError'])
                    proxmox.assert_called_once(); host_exec.assert_not_called()

    def test_extended_host_argv(self):
        from homelab_commander.tools import REGISTRY
        from homelab_commander.docker_tools import docker_tools
        from homelab_commander.tools import Tool
        from homelab_commander.structured_host import host_tool, proxmox_operation, docker_structured
        guest = {'node':'node1', 'kind':'vm', 'vmid':100}
        cases = [
            ('proxmox_clone_guest', {**guest,'newid':101,'name':'copy','storage':'local'}, ['pvesh','create','/nodes/node1/qemu/100/clone','--newid','101','--full','1','--storage','local','--name','copy','--output-format','json']),
            ('proxmox_guest_migrate', {**guest,'destination_node':'node2'}, ['pvesh','create','/nodes/node1/qemu/100/migrate','--target','node2','--output-format','json']),
            ('proxmox_guest_delete', guest, ['pvesh','delete','/nodes/node1/qemu/100','--output-format','json']),
            ('proxmox_create_snapshot', {**guest,'snapshot':'snap1'}, ['pvesh','create','/nodes/node1/qemu/100/snapshot','--snapname','snap1','--output-format','json']),
            ('proxmox_rollback_snapshot', {**guest,'snapshot':'snap1'}, ['pvesh','create','/nodes/node1/qemu/100/snapshot/snap1/rollback','--output-format','json']),
        ]
        with patch('homelab_commander.host_client.host_exec') as run:
            run.side_effect = lambda target, argv: {'exit_code':0, 'stdout':'node1\n' if argv == ['hostname','-s'] else json.dumps('UPID:node1:1:2:3:qmclone:100:root@pam:') if argv[0] == 'pvesh' else ''}
            for name, args, expected in cases:
                tool = host_tool(REGISTRY[name], {'lab': {}}, proxmox_operation(name), proxmox=True)
                self.assertTrue(tool.validate_arguments({**args,'target':'lab'}))
                tool.handler({**args,'target':'lab'})
                self.assertEqual(run.call_args.args, ('lab', expected))
            docker = {t.name:t for t in docker_tools(Tool)}
            for name, args, expected in [
                ('docker_remove_container', {'container_id':'a'*64}, ['docker','rm','a'*64]),
                ('docker_create_volume', {'name':'data'}, ['docker','volume','create','data']),
                ('docker_remove_volume', {'name':'data'}, ['docker','volume','rm','data']),
                ('docker_change_network', {'network':'net','container':'web','action':'connect'}, ['docker','network','connect','net','web']),
            ]:
                tool = host_tool(docker[name], {'lab': {}}, docker_structured(name))
                self.assertTrue(tool.validate_arguments({**args,'target':'lab'}))
                with patch('homelab_commander.structured_host.docker_local_action', return_value='{}') as socket_action:
                    tool.handler({**args,'target':'lab'})
                    socket_action.assert_called_once_with('lab', None, name, args)

class CollidingTransportDispatchTest(TestCase):
    def test_real_transport_dispatch_and_no_fallback(self):
        import shlex
        with TemporaryDirectory() as tmp:
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'lab': 'agent-1'}))
            env = {'HOMELAB_COMMANDER_DOCKER_SOCKET': '/tmp/synthetic.sock',
                   'HOMELAB_COMMANDER_AGENT_LINKS': str(links), 'HOMELAB_COMMANDER_SSH_STATE': tmp}
            with patch.dict(os.environ, env, clear=True), \
                 patch('homelab_commander.host_client._managed_profiles', return_value={'lab': {}}), \
                 patch('homelab_commander.host_client._managed_argv', side_effect=lambda a, p, c: [c]), \
                 patch('homelab_commander.host_client._exchange') as ssh, \
                 patch('homelab_commander.host_client._gateway_call') as agent, \
                 patch('homelab_commander.docker.Docker._request') as api:
                running = [False]
                cid = 'a' * 64
                def engine(method, path):
                    if method == 'POST':
                        running[0] = True
                        return {'status': 204, 'body': ''}
                    body = {'Id': cid, 'Name': '/web', 'State': {'Running': running[0],
                            'Status': 'running' if running[0] else 'exited'}}
                    return {'status': 200, 'body': json.dumps(body)}
                agent.side_effect = lambda identity, req: engine(req['method'], req['path'])
                ssh.side_effect = lambda argv, data, **kw: engine(json.loads(data)['method'], json.loads(data)['path'])
                api.side_effect = lambda method, path, expected, **kw: (lambda r: json.loads(r['body']) if r['body'] else None)(engine(method, path))
                registry = configured_registry(os.environ)
                store = PolicyStore(Path(tmp) / 'policy.sqlite')
                operator = Actor('operator:fixture', Role.OPERATOR)
                guard = InvocationPolicy(DecisionAdapter(store), Actor('client:fixture', Role.EXTERNAL), configured_resolver())
                server = Server(None, registry=registry, audit=StringIO(), local_tools=frozenset(registry),
                                local_writes=frozenset(registry), invocation_policy=guard,
                                semantic_approval_queue=SemanticApprovalQueue(Path(tmp) / 'queue.sqlite'))
                server.handle({'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                    'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}}})
                server.handle({'jsonrpc':'2.0','method':'notifications/initialized'})
                binding = next(b for b in server.operation_bindings.values() if b.id == 'docker.docker_start_container')
                revision = store.set_action(operator, 0, 'container.start', ask=False).revision
                def call(target=None):
                    params = {'container':'web', **({'target':target} if target else {})}
                    return server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call', 'params':{
                        'name':binding.tool,'arguments':{'operation':binding.id,'parameters':params}}})['result']
                for target, selected in [(None, api), ('api:configured', api), ('host:lab', agent), ('host:ssh:lab', ssh)]:
                    api.reset_mock(); agent.reset_mock(); ssh.reset_mock(); running[0] = False
                    self.assertFalse(call(target)['isError'])
                    self.assertEqual([api.call_count, agent.call_count, ssh.call_count],
                                     [3 * int(selected is api), 3 * int(selected is agent), 3 * int(selected is ssh)])
                self.assertEqual(json.loads(ssh.call_args.args[1])['operation'], 'docker_local')
                api.reset_mock(); agent.reset_mock(); ssh.reset_mock()
                agent.side_effect = RuntimeError('transport failure')
                call('host:lab')
                agent.assert_called_once(); ssh.assert_not_called(); api.assert_not_called()
                agent.side_effect = lambda identity, req: engine(req['method'], req['path'])
                api.reset_mock(); agent.reset_mock(); ssh.reset_mock()
                api.side_effect = RuntimeError('local API unavailable')
                call('api:configured')
                api.assert_called_once(); agent.assert_not_called(); ssh.assert_not_called()
                api.side_effect = lambda method, path, expected, **kw: (lambda r: json.loads(r['body']) if r['body'] else None)(engine(method, path))
                api.reset_mock(); agent.reset_mock(); ssh.reset_mock()
                ssh.side_effect = OSError('ssh unavailable')
                call('host:ssh:lab')
                ssh.assert_called_once(); agent.assert_not_called(); api.assert_not_called()
                ssh.side_effect = None
                revision = store.set_action(operator, revision, 'container.start', forbidden=True).revision
                api.reset_mock(); agent.reset_mock(); ssh.reset_mock()
                for target in (None, 'api:configured', 'host:lab', 'host:ssh:lab'):
                    self.assertIn('operation forbidden', call(target)['content'][0]['text'])
                api.assert_not_called(); agent.assert_not_called(); ssh.assert_not_called()

class AdditionalStructuredMappingsTest(TestCase):
    def test_backup_restore_and_docker_mappings(self):
        from homelab_commander.tools import REGISTRY
        from homelab_commander.structured_host import host_tool, proxmox_operation
        with patch('homelab_commander.host_client.host_exec') as run:
            def reply(target, argv):
                path = argv[2] if argv[0] == 'pvesh' else ''
                if argv == ['hostname', '-s']:
                    value = 'node1\n'
                elif path.endswith('/status/current'):
                    value = json.dumps({'status': 'running', 'vmid': 100})
                elif path.endswith('/content'):
                    value = json.dumps([{'volid': 'local:backup/vzdump-qemu-100-2026_01_01-00_00_00.vma.zst'}])
                elif path.endswith('/storage'):
                    value = json.dumps([{'storage': 'local', 'active': 1}])
                elif path == '/cluster/nextid':
                    value = json.dumps('100')
                elif path.endswith('/vzdump'):
                    value = json.dumps('UPID:node1:1:2:3:vzdump:100:root@pam:')
                elif path.endswith('/qemu'):
                    value = json.dumps('UPID:node1:1:2:3:qmrestore:100:root@pam:')
                else:
                    value = ''
                return {'exit_code': 0, 'stdout': value}
            run.side_effect = reply
            base = {'node':'node1', 'kind':'vm', 'vmid':100, 'storage':'local'}
            cases = [
                ('proxmox_guest_backup', base, ['pvesh','create','/nodes/node1/vzdump','--vmid','100','--storage','local','--mode','snapshot','--compress','zstd','--remove','0','--output-format','json']),
                ('proxmox_guest_restore', {**base, 'volume':'local:backup/vzdump-qemu-100-2026_01_01-00_00_00.vma.zst'},
                 ['pvesh','create','/nodes/node1/qemu','--vmid','100','--force','0','--start','0','--storage','local','--archive','local:backup/vzdump-qemu-100-2026_01_01-00_00_00.vma.zst','--output-format','json']),
            ]
            for name, args, expected in cases:
                tool = host_tool(REGISTRY[name], {'lab': {}}, proxmox_operation(name), proxmox=True,
                                 new_guest=name == 'proxmox_guest_restore')
                self.assertTrue(tool.validate_arguments({**args, 'target':'lab'}))
                tool.handler({**args, 'target':'lab'})
                self.assertEqual(run.call_args.args, ('lab', expected))
        with TemporaryDirectory() as tmp:
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'lab':'agent-1'}))
            with patch.dict(os.environ, {'HOMELAB_COMMANDER_AGENT_LINKS':str(links)}, clear=True):
                registry = configured_registry(os.environ)
                cases = [
                    ('docker_create_network', {'name':'net','internal':True}, ['docker','network','create','--driver','bridge','--internal','net']),
                    ('docker_remove_network', {'network_id':'a'*64}, ['docker','network','rm','a'*64]),
                    ('docker_pull_image', {'reference':'nginx:stable'}, ['docker','image','pull','nginx:stable']),
                    ('docker_tag_image', {'image_id':'sha256:'+'a'*64,'reference':'nginx:stable'}, ['docker','image','tag','sha256:'+'a'*64,'nginx:stable']),
                    ('docker_remove_image', {'image_id':'sha256:'+'a'*64}, ['docker','image','rm','--no-prune','sha256:'+'a'*64]),
                ]
                with patch('homelab_commander.host_client.host_exec', return_value={'exit_code':0}) as run:
                    for name, args, expected in cases:
                        tool = registry[name]
                        params = {**args, 'target':'lab'}
                        self.assertTrue(tool.validate_arguments(params), name)
                        if name in ('docker_create_network', 'docker_remove_network'):
                            with patch('homelab_commander.structured_host.docker_local_action', return_value='{}') as socket_action:
                                tool.handler(params)
                                socket_action.assert_called_once_with('lab', 'outbound-agent', name, args)
                        else:
                            tool.handler(params)
                            self.assertEqual(run.call_args.args, ('lab', expected))
                    self.assertFalse(registry['docker_pull_image'].validate_arguments({'target':'lab','reference':'--help'}))
                    self.assertFalse(registry['docker_remove_network'].validate_arguments({'target':'lab','network_id':'--force'}))


class ProxmoxConfigHostTest(TestCase):
    def test_digest_checked_configuration_commands_and_readback(self):
        from homelab_commander.structured_host import proxmox_config
        base = {'node': 'node1', 'kind': 'container', 'vmid': 101, 'digest': 'a' * 40}
        cases = [
            ('proxmox_guest_rename', {'name': 'guest'}, ['--hostname', 'guest'], {'hostname': 'guest'}),
            ('proxmox_guest_startup', {'onboot': True, 'startup': {'order': 2, 'up': 5}},
             ['--onboot', '1', '--startup', 'order=2,up=5'], {'onboot': 1, 'startup': 'order=2,up=5'}),
            ('proxmox_guest_startup', {'startup': None}, ['--delete', 'startup'], {}),
        ]
        for name, fields, options, observed in cases:
            with self.subTest(name=name, fields=fields):
                calls = []
                def run(argv):
                    calls.append(argv)
                    return {'exit_code': 0, 'stdout': json.dumps({**observed, 'digest': 'b' * 40})}
                result = json.loads(proxmox_config(run, name, {**base, **fields}))
                path = '/nodes/node1/lxc/101/config'
                self.assertEqual(calls, [['pvesh', 'set', path, '--digest', 'a' * 40, *options],
                                         ['pvesh', 'get', path, '--output-format', 'json']])
                self.assertEqual(result['state'], 'configured')

    def test_failed_write_or_unconfirmed_readback_does_not_claim_success(self):
        from homelab_commander.structured_host import proxmox_config
        from homelab_commander.host_client import HostClientError
        params = {'node': 'node1', 'kind': 'vm', 'vmid': 100, 'digest': 'a' * 40, 'cores': 2}
        for replies in ([{'exit_code': 1}],
                        [{'exit_code': 0}, {'exit_code': 0, 'stdout': json.dumps({'cores': 3, 'digest': 'b' * 40})}]):
            with self.subTest(replies=replies):
                with self.assertRaises(HostClientError):
                    proxmox_config(lambda argv: replies.pop(0), 'proxmox_guest_resources', params)

class HostCatalogStartupTest(TestCase):
    def test_missing_gateway_preserves_static_alias_without_discovery(self):
        with TemporaryDirectory() as tmp:
            links = Path(tmp) / 'links.json'
            links.write_text(json.dumps({'lab': 'fixture-agent'}))
            env = {'HOMELAB_COMMANDER_AGENT_LINKS': str(links),
                   'HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET': str(Path(tmp) / 'missing.sock')}
            with patch('homelab_commander.host_client._gateway_call') as gateway:
                registry = configured_registry(env)
            gateway.assert_not_called()
            self.assertIn('docker_start_container', registry)
            self.assertTrue(registry['docker_start_container'].validate_arguments(
                {'target': 'lab', 'container': 'web'}))

    def test_existing_gateway_still_discovers_enrolled_alias(self):
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'gateway.sock')
            Path(path).touch()
            env = {'HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET': path}
            with patch('homelab_commander.host_client._gateway_call',
                       return_value={'agents': [{'agent_id': 'fixture', 'connection': 'connected'}]}) as gateway:
                registry = configured_registry(env)
            gateway.assert_called()
            self.assertTrue(registry['docker_start_container'].validate_arguments(
                {'target': 'agent.fixture', 'container': 'web'}))
